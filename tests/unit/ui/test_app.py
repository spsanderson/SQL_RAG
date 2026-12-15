"""
Unit tests for Streamlit UI application (src/ui/app.py).
"""
import importlib
import json
import os
from unittest.mock import MagicMock, patch

import pandas as pd
from pydantic import SecretStr
import pytest

from src.core.config import AppConfig, SecurityConfig
from src.core.exceptions import ConfigurationError, LLMGenerationError, SecurityError
from src.database.models import DatabaseConfig
from src.llm.models import LLMConfig
from src.rag.models import RAGConfig
from src.ui import app as ui_app


def _make_app_config(security: SecurityConfig) -> AppConfig:
    return AppConfig(
        database=DatabaseConfig(
            host="localhost",
            port=1433,
            database="demo.db",
            username="readonly_user",
            password="",
            type="sqlite",
        ),
        llm=LLMConfig(model_name="sqlcoder:7b"),
        rag=RAGConfig(),
        logging={},
        security=security,
    )


class _DummyContext:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_import_has_no_set_page_config_side_effect():
    """Importing src.ui.app must not invoke st.set_page_config at module level."""
    with patch("streamlit.set_page_config") as mock_page_cfg:
        importlib.reload(ui_app)
        mock_page_cfg.assert_not_called()


def test_verify_credentials_fail_closed_when_unconfigured():
    """Auth enabled with no token/basic creds must reject all login attempts."""
    sec = SecurityConfig(auth_enabled=True)
    assert ui_app.is_auth_configured(sec) is False
    assert ui_app.verify_credentials(sec, token="anything") is False
    assert ui_app.verify_credentials(sec, username="admin", password="secret") is False
    assert ui_app.verify_credentials(sec) is False


def test_verify_credentials_token_auth():
    """Token authentication uses constant-time comparison and accepts valid token."""
    sec = SecurityConfig(auth_enabled=True, auth_token="super-secret-token")
    assert isinstance(sec.auth_token, SecretStr)
    assert "super-secret-token" not in str(sec.model_dump())
    assert ui_app.is_auth_configured(sec) is True
    assert ui_app.verify_credentials(sec, token="super-secret-token") is True
    assert ui_app.verify_credentials(sec, token="  super-secret-token  ") is True
    assert ui_app.verify_credentials(sec, token="wrong-token") is False
    assert ui_app.verify_credentials(sec, token="") is False


def test_verify_credentials_basic_auth():
    """Username + password authentication validates both fields strictly."""
    sec = SecurityConfig(
        auth_enabled=True,
        auth_username="analyst",
        auth_password="strong-password!",
    )
    assert isinstance(sec.auth_password, SecretStr)
    assert "strong-password!" not in str(sec.model_dump())
    assert ui_app.is_auth_configured(sec) is True
    assert (
        ui_app.verify_credentials(
            sec, username="analyst", password="strong-password!"
        )
        is True
    )
    assert (
        ui_app.verify_credentials(
            sec, username="analyst", password="wrong-password"
        )
        is False
    )
    assert (
        ui_app.verify_credentials(
            sec, username="other", password="strong-password!"
        )
        is False
    )


def test_verify_credentials_disabled_auth():
    """When auth_enabled is False, verify_credentials allows access."""
    sec = SecurityConfig(auth_enabled=False)
    assert ui_app.verify_credentials(sec) is True


def test_require_authentication_fail_closed_stops_app():
    """require_authentication fails closed and calls st.stop() when unconfigured."""
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=True))
    fake_state = {}

    with patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "error") as mock_error, \
         patch.object(ui_app.st, "info") as mock_info, \
         patch.object(ui_app.st, "stop") as mock_stop:
        allowed = ui_app.require_authentication(app_cfg)

    assert allowed is False
    mock_error.assert_called_once()
    mock_info.assert_called_once()
    mock_stop.assert_called_once()


def test_require_authentication_valid_token_submission():
    """Valid token submission sets authenticated session state and triggers rerun."""
    app_cfg = _make_app_config(
        SecurityConfig(auth_enabled=True, auth_token="valid-token")
    )
    fake_state = {}

    with patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "subheader"), \
         patch.object(ui_app.st, "form", return_value=_DummyContext()), \
         patch.object(ui_app.st, "text_input", return_value="valid-token"), \
         patch.object(ui_app.st, "form_submit_button", return_value=True), \
         patch.object(ui_app.st, "rerun") as mock_rerun, \
         patch.object(ui_app.st, "stop") as mock_stop:
        allowed = ui_app.require_authentication(app_cfg)

    assert allowed is True
    assert fake_state["authenticated"] is True
    assert fake_state["auth_method"] == "token"
    mock_rerun.assert_called_once()
    mock_stop.assert_not_called()


def test_require_authentication_invalid_credentials_blocks():
    """Invalid login submission displays error and stops execution."""
    app_cfg = _make_app_config(
        SecurityConfig(
            auth_enabled=True,
            auth_username="admin",
            auth_password="correct",
        )
    )
    fake_state = {}

    with patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "subheader"), \
         patch.object(ui_app.st, "form", return_value=_DummyContext()), \
         patch.object(ui_app.st, "text_input", side_effect=["admin", "wrong"]), \
         patch.object(ui_app.st, "form_submit_button", return_value=True), \
         patch.object(ui_app.st, "error") as mock_error, \
         patch.object(ui_app.st, "stop") as mock_stop:
        allowed = ui_app.require_authentication(app_cfg)

    assert allowed is False
    assert fake_state.get("authenticated") is not True
    mock_error.assert_called_once()
    mock_stop.assert_called_once()


def test_require_authentication_logout_clears_session():
    """Authenticated user sees Logout button that clears session state."""
    app_cfg = _make_app_config(
        SecurityConfig(auth_enabled=True, auth_token="valid-token")
    )
    fake_state = {
        "authenticated": True,
        "auth_method": "token",
        "messages": [{"role": "user", "content": "hi"}],
    }

    with patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "sidebar", _DummyContext()), \
         patch.object(ui_app.st, "caption"), \
         patch.object(ui_app.st, "button", return_value=True), \
         patch.object(ui_app.st, "rerun") as mock_rerun:
        allowed = ui_app.require_authentication(app_cfg)

    assert allowed is True
    assert fake_state["authenticated"] is False
    assert "messages" not in fake_state
    mock_rerun.assert_called_once()


def test_sanitize_error_message_hides_internal_details():
    """Sanitized messages never leak DB errors, connection strings, or paths."""
    secret_err = RuntimeError(
        "pyodbc.ProgrammingError: [42S02] Invalid object 'dbo.Patients' on 10.0.0.5"
    )
    msg = ui_app.sanitize_error_message(secret_err)
    assert "pyodbc" not in msg
    assert "10.0.0.5" not in msg
    assert "Patients" not in msg

    sec_msg = ui_app.sanitize_error_message(SecurityError("DROP blocked"))
    assert "security validation" in sec_msg.lower()
    assert "DROP" not in sec_msg

    llm_msg = ui_app.sanitize_error_message(LLMGenerationError("http://10.0.0.1:11434"))
    assert "language model" in llm_msg.lower()
    assert "10.0.0.1" not in llm_msg

    init_msg = ui_app.sanitize_error_message(secret_err, context="init")
    assert "initialize" in init_msg.lower()
    assert "10.0.0.5" not in init_msg


def test_get_orchestrator_propagates_errors_without_caching_none():
    """get_orchestrator must raise on failure instead of returning None."""
    ui_app.get_orchestrator.clear()
    with patch.object(
        ui_app, "load_app_config", side_effect=ConfigurationError("bad cfg")
    ):
        with pytest.raises(ConfigurationError):
            ui_app.get_orchestrator()
    ui_app.get_orchestrator.clear()


def test_get_orchestrator_skips_cwd_schema_json_unless_configured(tmp_path):
    """get_orchestrator does not load CWD schema.json unless SCHEMA_JSON_PATH is set."""
    ui_app.get_orchestrator.clear()
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False))

    with patch.dict(os.environ, {}, clear=True), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "ConnectionPool"), \
         patch.object(ui_app, "QueryExecutor"), \
         patch.object(ui_app, "OllamaClient"), \
         patch.object(ui_app, "EmbeddingService"), \
         patch.object(ui_app, "VectorStore"), \
         patch.object(ui_app, "ContextRetriever"), \
         patch.object(ui_app, "PromptBuilder") as mock_pb, \
         patch.object(ui_app, "SQLParser"), \
         patch.object(ui_app, "SQLValidator") as mock_validator_cls, \
         patch.object(ui_app, "RAGOrchestrator") as mock_orch_cls:
        ui_app.get_orchestrator()

    mock_pb.assert_called_once_with(dialect="SQLite")
    mock_validator_cls.assert_not_called()
    assert mock_orch_cls.call_args.kwargs["validator"] is None
    ui_app.get_orchestrator.clear()


def test_get_orchestrator_uses_explicit_schema_json_path(tmp_path):
    """Explicit SCHEMA_JSON_PATH passes dialect and max_rows into SQLValidator."""
    ui_app.get_orchestrator.clear()
    schema_file = tmp_path / "custom_schema.json"
    schema_file.write_text("{}", encoding="utf-8")
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False))
    app_cfg.database.max_rows = 250

    with patch.dict(os.environ, {"SCHEMA_JSON_PATH": str(schema_file)}, clear=True), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "ConnectionPool"), \
         patch.object(ui_app, "QueryExecutor"), \
         patch.object(ui_app, "OllamaClient"), \
         patch.object(ui_app, "EmbeddingService"), \
         patch.object(ui_app, "VectorStore"), \
         patch.object(ui_app, "ContextRetriever"), \
         patch.object(ui_app, "PromptBuilder"), \
         patch.object(ui_app, "SQLParser"), \
         patch.object(ui_app, "SQLValidator") as mock_validator_cls, \
         patch.object(ui_app, "RAGOrchestrator") as mock_orch_cls:
        ui_app.get_orchestrator()

    mock_validator_cls.assert_called_once_with(
        schema_json_path=str(schema_file),
        dialect="sqlite",
        max_rows=250,
    )
    assert (
        mock_orch_cls.call_args.kwargs["validator"]
        is mock_validator_cls.return_value
    )
    ui_app.get_orchestrator.clear()


@pytest.mark.parametrize(
    "db_type,expected_dialect,max_rows",
    [
        ("sqlite", "sqlite", 20),
        ("sqlserver", "tsql", 40),
    ],
)
def test_get_orchestrator_schema_validator_dialect_and_max_rows_behavior(
    tmp_path, db_type, expected_dialect, max_rows
):
    """SQLValidator built by get_orchestrator enforces active dialect and max_rows."""
    ui_app.get_orchestrator.clear()
    schema_file = tmp_path / "schema.json"
    schema_file.write_text(
        json.dumps(
            {"Patients": {"columns": [{"name": "FirstName", "type": "TEXT"}]}}
        ),
        encoding="utf-8",
    )
    app_cfg = AppConfig(
        database=DatabaseConfig(
            host="localhost",
            port=1433,
            database="demo.db",
            username="readonly_user",
            password="secret",
            type=db_type,
            max_rows=max_rows,
        ),
        llm=LLMConfig(model_name="sqlcoder:7b"),
        rag=RAGConfig(),
        logging={},
        security=SecurityConfig(auth_enabled=False),
    )

    with patch.dict(os.environ, {"SCHEMA_JSON_PATH": str(schema_file)}, clear=True), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "ConnectionPool"), \
         patch.object(ui_app, "QueryExecutor"), \
         patch.object(ui_app, "OllamaClient"), \
         patch.object(ui_app, "EmbeddingService"), \
         patch.object(ui_app, "VectorStore"), \
         patch.object(ui_app, "ContextRetriever"), \
         patch.object(ui_app, "PromptBuilder"), \
         patch.object(ui_app, "SQLParser"), \
         patch.object(ui_app, "RAGOrchestrator") as mock_orch_cls:
        ui_app.get_orchestrator()

    validator = mock_orch_cls.call_args.kwargs["validator"]
    assert validator.dialect == expected_dialect
    assert validator.max_rows == max_rows

    if expected_dialect == "sqlite":
        assert validator.validate("SELECT `FirstName` FROM `Patients` LIMIT 10") is True
        with pytest.raises(SecurityError):
            validator.validate("SELECT TOP 10 FirstName FROM Patients")
        with pytest.raises(SecurityError):
            validator.validate("SELECT FirstName FROM Patients LIMIT 25")
    else:
        assert validator.validate("SELECT TOP 10 FirstName FROM Patients") is True
        with pytest.raises(SecurityError):
            validator.validate("SELECT TOP 50 FirstName FROM Patients")

    ui_app.get_orchestrator.clear()


def test_build_chat_history_includes_sql_and_caps_length():
    """Assistant history includes generated SQL and caps total messages."""
    messages = [
        {"role": "user", "content": f"q{i}"}
        if i % 2 == 0
        else {
            "role": "assistant",
            "content": "Here are the results:",
            "sql": f"SELECT {i} LIMIT 10",
        }
        for i in range(10)
    ]

    history = ui_app.build_chat_history(messages, max_messages=4)
    assert len(history) == 4
    assert history[0] == {"role": "user", "content": "q6"}
    assert "SQL: SELECT 7 LIMIT 10" in history[1]["content"]
    assert "SQL: SELECT 9 LIMIT 10" in history[3]["content"]


def test_build_result_dataframe_preserves_columns_on_zero_rows():
    """0-row query results must preserve column headers in DataFrame."""
    df = ui_app.build_result_dataframe(
        {"columns": ["patient_id", "visit_date"], "rows": [], "row_count": 0}
    )
    assert isinstance(df, pd.DataFrame)
    assert list(df.columns) == ["patient_id", "visit_date"]
    assert len(df) == 0


def test_main_history_not_duplicated_and_errors_sanitized():
    """main() builds history before appending prompt and records sanitized errors."""
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False))

    class _AttrDict(dict):
        def __getattr__(self, item):
            return self[item]

        def __setattr__(self, key, value):
            self[key] = value

    fake_state = _AttrDict(
        messages=[
            {"role": "user", "content": "first question"},
            {
                "role": "assistant",
                "content": "Here are the results:",
                "sql": "SELECT id FROM patients LIMIT 5",
            },
        ]
    )
    mock_orch = MagicMock()
    mock_orch.process_query.return_value = {
        "status": "error",
        "error": "sqlite3.OperationalError: secret internal path C:/db/prod.db",
    }

    with patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "set_page_config"), \
         patch.object(ui_app.st, "title"), \
         patch.object(ui_app.st, "chat_message", return_value=_DummyContext()), \
         patch.object(ui_app.st, "spinner", return_value=_DummyContext()), \
         patch.object(ui_app.st, "expander", return_value=_DummyContext()), \
         patch.object(ui_app.st, "markdown"), \
         patch.object(ui_app.st, "code"), \
         patch.object(ui_app.st, "dataframe"), \
         patch.object(ui_app.st, "error") as mock_error, \
         patch.object(ui_app.st, "chat_input", return_value="second question"), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "get_orchestrator", return_value=mock_orch):
        ui_app.main()

    # Verify current prompt was NOT duplicated in history
    call_args = mock_orch.process_query.call_args
    assert call_args.args == ("second question",)
    passed_history = call_args.kwargs["history"]
    assert len(passed_history) == 2
    assert passed_history[0]["content"] == "first question"
    assert "SELECT id FROM patients LIMIT 5" in passed_history[1]["content"]
    assert all(m["content"] != "second question" for m in passed_history)

    # Verify sanitized error was displayed AND recorded in session messages
    shown_error = mock_error.call_args.args[0]
    assert "sqlite3" not in shown_error
    assert "prod.db" not in shown_error
    assert fake_state.messages[-1] == {"role": "assistant", "content": shown_error}


def test_sanitize_error_message_reexported_and_handles_database_error():
    """src.ui.app re-exports sanitize_error_message from src.core.sanitization."""
    from src.core.exceptions import DatabaseError
    from src.core.sanitization import sanitize_error_message as core_sanitize

    assert ui_app.sanitize_error_message is core_sanitize
    db_err = DatabaseError("pyodbc: [42S22] Invalid column 'SSN' for John Doe 1234")
    msg = ui_app.sanitize_error_message(db_err)
    assert "database query error" in msg.lower()
    for leaked in ("pyodbc", "42S22", "SSN", "John Doe", "1234"):
        assert leaked not in msg


def test_get_orchestrator_wires_schema_loader_and_query_cache():
    """get_orchestrator instantiates and passes SchemaLoader and QueryResultCache."""
    ui_app.get_orchestrator.clear()
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False))
    app_cfg.database.schema_cache_enabled = True
    app_cfg.database.schema_cache_ttl = 1800.0
    app_cfg.cache.enabled = True
    app_cfg.cache.ttl_seconds = 120.0
    app_cfg.cache.max_entries = 64

    with patch.dict(os.environ, {}, clear=True), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "ConnectionPool") as mock_pool_cls, \
         patch.object(ui_app, "QueryExecutor"), \
         patch.object(ui_app, "OllamaClient"), \
         patch.object(ui_app, "EmbeddingService"), \
         patch.object(ui_app, "VectorStore"), \
         patch.object(ui_app, "ContextRetriever"), \
         patch.object(ui_app, "PromptBuilder"), \
         patch.object(ui_app, "SQLParser"), \
         patch.object(ui_app, "SchemaLoader") as mock_schema_loader_cls, \
         patch.object(ui_app, "QueryResultCache") as mock_cache_cls, \
         patch.object(ui_app, "RAGOrchestrator") as mock_orch_cls:
        ui_app.get_orchestrator()

    mock_schema_loader_cls.assert_called_once_with(
        mock_pool_cls.return_value, cache_ttl=1800.0
    )
    mock_cache_cls.assert_called_once_with(
        enabled=True, ttl_seconds=120.0, max_entries=64
    )
    assert (
        mock_orch_cls.call_args.kwargs["schema_loader"]
        is mock_schema_loader_cls.return_value
    )
    assert (
        mock_orch_cls.call_args.kwargs["query_cache"]
        is mock_cache_cls.return_value
    )
    ui_app.get_orchestrator.clear()


def test_get_orchestrator_disables_schema_cache_ttl_when_disabled():
    """When schema_cache_enabled is False, SchemaLoader receives cache_ttl=0.0."""
    ui_app.get_orchestrator.clear()
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False))
    app_cfg.database.schema_cache_enabled = False
    app_cfg.database.schema_cache_ttl = 3600.0

    with patch.dict(os.environ, {}, clear=True), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "ConnectionPool") as mock_pool_cls, \
         patch.object(ui_app, "QueryExecutor"), \
         patch.object(ui_app, "OllamaClient"), \
         patch.object(ui_app, "EmbeddingService"), \
         patch.object(ui_app, "VectorStore"), \
         patch.object(ui_app, "ContextRetriever"), \
         patch.object(ui_app, "PromptBuilder"), \
         patch.object(ui_app, "SQLParser"), \
         patch.object(ui_app, "SchemaLoader") as mock_schema_loader_cls, \
         patch.object(ui_app, "QueryResultCache"), \
         patch.object(ui_app, "RAGOrchestrator"):
        ui_app.get_orchestrator()

    mock_schema_loader_cls.assert_called_once_with(
        mock_pool_cls.return_value, cache_ttl=0.0
    )
    ui_app.get_orchestrator.clear()


def test_require_authentication_basic_auth_sets_and_logout_clears_auth_username():
    """Basic auth stores stripped auth_username; token login and logout clear it."""
    sec = SecurityConfig(
        auth_enabled=True,
        auth_token="valid-token",
        auth_username="clinician1",
        auth_password="pw!",
    )
    app_cfg = _make_app_config(sec)

    # Basic auth login stores stripped auth_username
    basic_state = {}
    with patch.object(ui_app.st, "session_state", basic_state), \
         patch.object(ui_app.st, "subheader"), \
         patch.object(ui_app.st, "caption"), \
         patch.object(ui_app.st, "form", return_value=_DummyContext()), \
         patch.object(ui_app.st, "text_input", side_effect=["", "  clinician1  ", "pw!"]), \
         patch.object(ui_app.st, "form_submit_button", return_value=True), \
         patch.object(ui_app.st, "rerun"), \
         patch.object(ui_app.st, "stop"):
        assert ui_app.require_authentication(app_cfg) is True

    assert basic_state["authenticated"] is True
    assert basic_state["auth_method"] == "basic"
    assert basic_state["auth_username"] == "clinician1"

    # Token login clears stale auth_username
    token_state = {"auth_username": "stale_user"}
    with patch.object(ui_app.st, "session_state", token_state), \
         patch.object(ui_app.st, "subheader"), \
         patch.object(ui_app.st, "caption"), \
         patch.object(ui_app.st, "form", return_value=_DummyContext()), \
         patch.object(ui_app.st, "text_input", side_effect=["valid-token", "", ""]), \
         patch.object(ui_app.st, "form_submit_button", return_value=True), \
         patch.object(ui_app.st, "rerun"), \
         patch.object(ui_app.st, "stop"):
        assert ui_app.require_authentication(app_cfg) is True

    assert token_state["auth_method"] == "token"
    assert "auth_username" not in token_state

    # Logout clears auth_username
    logout_state = {
        "authenticated": True,
        "auth_method": "basic",
        "auth_username": "clinician1",
        "messages": [],
    }
    with patch.object(ui_app.st, "session_state", logout_state), \
         patch.object(ui_app.st, "sidebar", _DummyContext()), \
         patch.object(ui_app.st, "caption"), \
         patch.object(ui_app.st, "button", return_value=True), \
         patch.object(ui_app.st, "rerun"):
        ui_app.require_authentication(app_cfg)

    assert "auth_username" not in logout_state


def test_process_user_query_preserves_legacy_and_forwards_optional_kwargs():
    """process_user_query preserves exact legacy kwargs and forwards optional ones."""
    mock_orch = MagicMock()
    mock_orch.process_query.return_value = {"status": "success"}

    ui_app.process_user_query(mock_orch, "count patients", history=[])
    mock_orch.process_query.assert_called_once_with("count patients", history=[])

    mock_orch.process_query.reset_mock()
    ui_app.process_user_query(
        mock_orch,
        "count patients",
        history=[{"role": "user", "content": "hi"}],
        user_id="alice",
        role="analyst",
        bypass_cache=True,
        synthesize=False,
    )
    mock_orch.process_query.assert_called_once_with(
        "count patients",
        history=[{"role": "user", "content": "hi"}],
        user_id="alice",
        role="analyst",
        bypass_cache=True,
        synthesize=False,
    )


def test_main_displays_synthesized_nl_answer_and_metrics_caption():
    """main() displays synthesized NL answer, metrics caption, dataframe, and SQL."""
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False, default_role="analyst"))

    class _AttrDict(dict):
        def __getattr__(self, item):
            return self[item]

        def __setattr__(self, key, value):
            self[key] = value

    fake_state = _AttrDict(
        messages=[],
        authenticated=True,
        auth_username="dr_smith",
    )
    mock_orch = MagicMock()
    mock_orch.stream_answer = None
    mock_orch.process_query.return_value = {
        "status": "success",
        "answer": "There are 42 active patients.",
        "generated_sql": "SELECT COUNT(*) AS cnt FROM Patients",
        "data": {
            "columns": ["cnt"],
            "rows": [{"cnt": 42}],
            "row_count": 1,
            "truncated": False,
        },
        "summary_stats": {"row_count": 1, "column_count": 1, "truncated": False},
        "cached": True,
        "total_duration": 0.25,
    }

    with patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "set_page_config"), \
         patch.object(ui_app.st, "title"), \
         patch.object(ui_app.st, "chat_message", return_value=_DummyContext()), \
         patch.object(ui_app.st, "spinner", return_value=_DummyContext()), \
         patch.object(ui_app.st, "expander", return_value=_DummyContext()), \
         patch.object(ui_app.st, "markdown") as mock_markdown, \
         patch.object(ui_app.st, "caption") as mock_caption, \
         patch.object(ui_app.st, "code"), \
         patch.object(ui_app.st, "dataframe") as mock_df, \
         patch.object(ui_app.st, "chat_input", return_value="How many patients?"), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "get_orchestrator", return_value=mock_orch):
        ui_app.main()

    # User scope passed to orchestrator
    call_kwargs = mock_orch.process_query.call_args.kwargs
    assert call_kwargs["user_id"] == "dr_smith"
    assert call_kwargs["role"] == "analyst"

    # Prominent NL answer shown instead of "Here are the results:"
    shown_md = [c.args[0] for c in mock_markdown.call_args_list]
    assert "There are 42 active patients." in shown_md
    assert "Here are the results:" not in shown_md

    # Metrics caption + dataframe + stored message content
    caption_text = mock_caption.call_args.args[0]
    assert "1" in caption_text
    assert "0.25" in caption_text
    assert "cached" in caption_text.lower()
    mock_df.assert_called_once()
    assert fake_state.messages[-1]["content"] == "There are 42 active patients."
    assert fake_state.messages[-1]["sql"] == "SELECT COUNT(*) AS cnt FROM Patients"


def test_main_streams_answer_outside_spinner_and_passes_bypass_cache():
    """st.write_stream executes AFTER spinner.__exit__ and sidebar toggle sets bypass_cache."""
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False, default_role="viewer"))
    app_cfg.cache.enabled = True

    class _AttrDict(dict):
        def __getattr__(self, item):
            return self[item]

        def __setattr__(self, key, value):
            self[key] = value

    fake_state = _AttrDict(messages=[], authenticated=True)
    events = []

    class _TrackingSpinner:
        def __enter__(self):
            events.append("spinner_enter")
            return self

        def __exit__(self, exc_type, exc, tb):
            events.append("spinner_exit")
            return False

    def _fake_write_stream(gen):
        events.append("write_stream")
        return "".join(list(gen))

    mock_orch = MagicMock()
    mock_orch.process_query.return_value = {
        "status": "success",
        "generated_sql": "SELECT TOP 5 Name FROM Patients",
        "data": {
            "columns": ["Name"],
            "rows": [{"Name": "Alice"}],
            "row_count": 1,
            "truncated": False,
        },
        "cached": False,
        "total_duration": 0.5,
    }
    mock_orch.stream_answer.return_value = iter(["Found ", "1 patient."])

    with patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "set_page_config"), \
         patch.object(ui_app.st, "title"), \
         patch.object(ui_app.st, "sidebar", _DummyContext()), \
         patch.object(ui_app.st, "toggle", return_value=True, create=True) as mock_toggle, \
         patch.object(ui_app.st, "chat_message", return_value=_DummyContext()), \
         patch.object(ui_app.st, "spinner", return_value=_TrackingSpinner()), \
         patch.object(ui_app.st, "write_stream", side_effect=_fake_write_stream, create=True), \
         patch.object(ui_app.st, "expander", return_value=_DummyContext()), \
         patch.object(ui_app.st, "markdown"), \
         patch.object(ui_app.st, "caption"), \
         patch.object(ui_app.st, "code"), \
         patch.object(ui_app.st, "dataframe"), \
         patch.object(ui_app.st, "chat_input", return_value="List patients"), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "get_orchestrator", return_value=mock_orch):
        ui_app.main()

    mock_toggle.assert_called_once()
    call_kwargs = mock_orch.process_query.call_args.kwargs
    assert call_kwargs["user_id"] == "__token_user__"
    assert call_kwargs["role"] == "viewer"
    assert call_kwargs["bypass_cache"] is True
    assert call_kwargs["synthesize"] is False

    # Spinner must exit BEFORE write_stream is called
    assert events.index("spinner_exit") < events.index("write_stream")
    mock_orch.stream_answer.assert_called_once_with(
        "List patients",
        "SELECT TOP 5 Name FROM Patients",
        mock_orch.process_query.return_value["data"],
    )
    assert fake_state.messages[-1]["content"] == "Found 1 patient."


def test_main_database_error_and_logs_hide_raw_db_and_phi(caplog):
    """DatabaseError exceptions and error results emit zero raw DB details or PHI in UI or logs."""
    from src.core.exceptions import DatabaseError

    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False))

    class _AttrDict(dict):
        def __getattr__(self, item):
            return self[item]

        def __setattr__(self, key, value):
            self[key] = value

    fake_state = _AttrDict(messages=[])
    cause = RuntimeError(
        "mssql+pyodbc://sa:SuperSecret@10.20.30.40/ProdClinical: "
        "Invalid column 'SSN' for patient 'Jane Doe' 998877"
    )
    db_err = DatabaseError("Database query execution failed.")
    db_err.__cause__ = cause

    mock_orch = MagicMock()
    mock_orch.process_query.side_effect = db_err

    with caplog.at_level("ERROR"), \
         patch.object(ui_app.st, "session_state", fake_state), \
         patch.object(ui_app.st, "set_page_config"), \
         patch.object(ui_app.st, "title"), \
         patch.object(ui_app.st, "chat_message", return_value=_DummyContext()), \
         patch.object(ui_app.st, "spinner", return_value=_DummyContext()), \
         patch.object(ui_app.st, "markdown"), \
         patch.object(ui_app.st, "error") as mock_error, \
         patch.object(ui_app.st, "chat_input", return_value="Check SSN"), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "get_orchestrator", return_value=mock_orch):
        ui_app.main()

    shown_error = mock_error.call_args.args[0]
    assert "database query error" in shown_error.lower()

    all_logs = "\n".join(r.getMessage() for r in caplog.records)
    for sensitive in ("SuperSecret", "10.20.30.40", "ProdClinical", "SSN", "Jane Doe", "998877", "pyodbc"):
        assert sensitive not in shown_error
        assert sensitive not in all_logs
    for record in caplog.records:
        assert record.exc_info is None


def test_main_stream_fallback_and_non_stream_deterministic_summary():
    """Fallback deterministic summary renders when stream returns non-str or no answer."""
    app_cfg = _make_app_config(SecurityConfig(auth_enabled=False))

    class _AttrDict(dict):
        def __getattr__(self, item):
            return self[item]

        def __setattr__(self, key, value):
            self[key] = value

    # Case 1: st.write_stream returns None -> deterministic summary fallback
    fake_state_1 = _AttrDict(messages=[])
    mock_orch_1 = MagicMock()
    mock_orch_1.process_query.return_value = {
        "status": "success",
        "generated_sql": "SELECT COUNT(*) AS total FROM Visits",
        "data": {
            "columns": ["total"],
            "rows": [{"total": 7}],
            "row_count": 1,
            "truncated": False,
        },
        "summary_stats": {
            "row_count": 1,
            "column_count": 1,
            "truncated": False,
            "scalar_value": 7,
        },
    }
    mock_orch_1.stream_answer.return_value = iter([])

    with patch.object(ui_app.st, "session_state", fake_state_1), \
         patch.object(ui_app.st, "set_page_config"), \
         patch.object(ui_app.st, "title"), \
         patch.object(ui_app.st, "chat_message", return_value=_DummyContext()), \
         patch.object(ui_app.st, "spinner", return_value=_DummyContext()), \
         patch.object(ui_app.st, "write_stream", return_value=None, create=True), \
         patch.object(ui_app.st, "expander", return_value=_DummyContext()), \
         patch.object(ui_app.st, "markdown") as mock_md_1, \
         patch.object(ui_app.st, "caption"), \
         patch.object(ui_app.st, "code"), \
         patch.object(ui_app.st, "dataframe"), \
         patch.object(ui_app.st, "chat_input", return_value="Visit count"), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "get_orchestrator", return_value=mock_orch_1):
        ui_app.main()

    md_texts_1 = [c.args[0] for c in mock_md_1.call_args_list]
    assert any("total = 7" in t for t in md_texts_1)
    assert "total = 7" in fake_state_1.messages[-1]["content"]

    # Case 2: non-streaming and no pre-synthesized answer -> deterministic summary
    fake_state_2 = _AttrDict(messages=[])
    mock_orch_2 = MagicMock()
    mock_orch_2.stream_answer = None
    mock_orch_2.process_query.return_value = {
        "status": "success",
        "generated_sql": "SELECT id FROM Patients LIMIT 2",
        "data": {
            "columns": ["id"],
            "rows": [{"id": 1}, {"id": 2}],
            "row_count": 2,
            "truncated": True,
        },
    }

    with patch.object(ui_app.st, "session_state", fake_state_2), \
         patch.object(ui_app.st, "set_page_config"), \
         patch.object(ui_app.st, "title"), \
         patch.object(ui_app.st, "chat_message", return_value=_DummyContext()), \
         patch.object(ui_app.st, "spinner", return_value=_DummyContext()), \
         patch.object(ui_app.st, "expander", return_value=_DummyContext()), \
         patch.object(ui_app.st, "markdown") as mock_md_2, \
         patch.object(ui_app.st, "caption"), \
         patch.object(ui_app.st, "info") as mock_info, \
         patch.object(ui_app.st, "code"), \
         patch.object(ui_app.st, "dataframe"), \
         patch.object(ui_app.st, "chat_input", return_value="Show patients"), \
         patch.object(ui_app, "load_app_config", return_value=app_cfg), \
         patch.object(ui_app, "get_orchestrator", return_value=mock_orch_2):
        ui_app.main()

    md_texts_2 = [c.args[0] for c in mock_md_2.call_args_list]
    assert any("2 row(s)" in t for t in md_texts_2)
    assert "Here are the results:" not in md_texts_2
    mock_info.assert_called_once()


