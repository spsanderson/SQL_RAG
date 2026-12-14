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
