"""
Unit tests for Config (src/core/config.py).

Tests cover loading configuration from environment variables, YAML files,
SQLite vs SQL Server isolation, security config, logging YAML structure,
and error handling.
"""
import os
from unittest.mock import mock_open, patch

from pydantic import SecretStr
import pytest

from src.core.config import SecurityConfig, _substitute_env_vars, load_config
from src.core.exceptions import ConfigurationError


def test_load_config_defaults():
    """Test loading configuration with default values from repo config/*.yaml."""
    with patch.dict(os.environ, {"DB_PASSWORD": "default-password"}, clear=True):
        config = load_config()
        assert config.database.host == "localhost"
        assert config.database.type == "sqlserver"
        assert config.llm.model_name == "sqlcoder:7b"
        assert config.llm.base_url == "http://localhost:11434"
        assert config.rag.persist_directory == "./data/vector_db"
        assert config.security.auth_enabled is True
        # logging.yaml must have top-level root, not loggers.root
        assert "root" in config.logging
        assert "root" not in config.logging.get("loggers", {})
        # src logger defaults to INFO so DEBUG SQL/prompt logs stay off by default
        assert config.logging["loggers"]["src"]["level"] == "INFO"


def test_load_config_sqlite_does_not_overlay_sql_server():
    """SQLite config must NOT be overwritten by database.sql_server YAML values."""
    env_vars = {
        "DB_TYPE": "SQLite",
        "DB_NAME": "demo.db",
        "RAG_PERSIST_DIRECTORY": "./data/vector_db_demo",
        "OLLAMA_BASE_URL": "http://127.0.0.1:11435",
        "OLLAMA_MODEL": "sqlcoder:7b",
    }
    with patch.dict(os.environ, env_vars, clear=True):
        config = load_config()
        assert config.database.type == "SQLite"
        assert config.database.database == "demo.db"
        assert config.rag.persist_directory == "./data/vector_db_demo"
        assert config.llm.base_url == "http://127.0.0.1:11435"
        assert config.llm.model_name == "sqlcoder:7b"


def test_load_config_security_env_vars():
    """SecurityConfig picks up auth env vars as SecretStr without leaking plaintext."""
    env_vars = {
        "DB_TYPE": "sqlite",
        "DB_NAME": "demo.db",
        "APP_AUTH_TOKEN": "tok-123",
        "APP_AUTH_USERNAME": "clinician",
        "APP_AUTH_PASSWORD": "pw-secret",
    }
    with patch.dict(os.environ, env_vars, clear=True):
        config = load_config()
        assert isinstance(config.security, SecurityConfig)
        assert config.security.auth_enabled is True
        assert isinstance(config.security.auth_token, SecretStr)
        assert config.security.auth_token.get_secret_value() == "tok-123"
        assert config.security.auth_username == "clinician"
        assert isinstance(config.security.auth_password, SecretStr)
        assert config.security.auth_password.get_secret_value() == "pw-secret"
        assert "tok-123" not in repr(config.security)
        assert "pw-secret" not in repr(config.security)
        assert "tok-123" not in str(config.security.model_dump())
        assert "pw-secret" not in str(config.security.model_dump())
        assert "tok-123" not in config.security.model_dump_json()
        assert "pw-secret" not in config.security.model_dump_json()


def test_load_config_streamlit_token_fallback():
    """STREAMLIT_AUTH_TOKEN works as fallback when APP_AUTH_TOKEN is unset."""
    env_vars = {
        "DB_TYPE": "sqlite",
        "DB_NAME": "demo.db",
        "STREAMLIT_AUTH_TOKEN": "st-tok-999",
    }
    with patch.dict(os.environ, env_vars, clear=True):
        config = load_config()
        assert isinstance(config.security.auth_token, SecretStr)
        assert config.security.auth_token.get_secret_value() == "st-tok-999"


def test_load_config_file_with_env_substitution(tmp_path):
    """Override config file performs env var substitution."""
    cfg_file = tmp_path / "override.yaml"
    cfg_file.write_text(
        """
database:
  host: ${OVERRIDE_HOST:yaml-host}
  port: 5678
  password: yaml-password
llm:
  model_name: yaml-model
security:
  auth:
    enabled: false
""",
        encoding="utf-8",
    )
    with patch.dict(
        os.environ,
        {"OVERRIDE_HOST": "resolved-host", "DB_PASSWORD": "env-pw"},
        clear=True,
    ):
        config = load_config(str(cfg_file))
        assert config.database.host == "resolved-host"
        assert config.database.port == 5678
        assert config.llm.model_name == "yaml-model"
        assert config.security.auth_enabled is False


def test_load_config_missing_override_file_raises():
    """Providing a nonexistent config_path must raise ConfigurationError."""
    with patch.dict(os.environ, {"DB_PASSWORD": "pw"}, clear=True):
        with pytest.raises(ConfigurationError, match="Configuration file not found"):
            load_config("nonexistent_override_config.yaml")


def test_load_config_invalid_override_structure_raises(tmp_path):
    """Malformed override config raises ConfigurationError instead of raw errors."""
    cfg_file = tmp_path / "bad.yaml"
    cfg_file.write_text("database: not_a_dict\n", encoding="utf-8")
    with patch.dict(os.environ, {"DB_PASSWORD": "pw"}, clear=True):
        with pytest.raises(ConfigurationError):
            load_config(str(cfg_file))


def test_load_config_validation_error():
    """Missing password for non-sqlite database raises ConfigurationError."""
    with patch.dict(os.environ, {"DB_TYPE": "sqlserver"}, clear=True):
        with pytest.raises(ConfigurationError):
            load_config()


def test_load_config_invalid_port():
    """Invalid DB_PORT value raises ConfigurationError."""
    env_vars = {
        "DB_PORT": "not-a-number",
        "DB_PASSWORD": "test-password",
    }
    with patch.dict(os.environ, env_vars, clear=True):
        with pytest.raises(ConfigurationError) as exc_info:
            load_config()
        assert "Invalid DB_PORT value" in str(exc_info.value)


def test_load_config_from_non_root_cwd(tmp_path, monkeypatch):
    """load_config resolves config/ relative to project root when CWD lacks config/."""
    monkeypatch.chdir(tmp_path)
    with patch.dict(os.environ, {"DB_TYPE": "sqlite", "DB_NAME": "demo.db"}, clear=True):
        config = load_config()
        assert config.llm.model_name == "sqlcoder:7b"
        assert "root" in config.logging


def test_substitute_env_vars_supports_empty_and_colon_defaults():
    """_substitute_env_vars handles empty defaults and URLs/model tags with colons."""
    with patch.dict(os.environ, {}, clear=True):
        assert _substitute_env_vars("${UNSET_EMPTY:}") == ""
        assert (
            _substitute_env_vars("${OLLAMA_BASE_URL:http://localhost:11434}")
            == "http://localhost:11434"
        )
        assert _substitute_env_vars("${OLLAMA_MODEL:sqlcoder:7b}") == "sqlcoder:7b"


def test_secret_str_password_compatibility():
    """Verify password validation works whether password is str or SecretStr."""
    secret = SecretStr("my-secret")
    pw = secret.get_secret_value() if hasattr(secret, "get_secret_value") else secret
    assert pw == "my-secret"

    empty_secret = SecretStr("")
    empty_pw = (
        empty_secret.get_secret_value()
        if hasattr(empty_secret, "get_secret_value")
        else empty_secret
    )
    assert not empty_pw


def test_load_multiple_configs():
    """Test loading configuration from multiple YAML files."""
    with patch.dict(os.environ, {"DB_PASSWORD": "env-password"}, clear=True):
        with patch("os.path.exists") as mock_exists:
            mock_exists.return_value = True

            mock_files = {
                os.path.join("config", "database.yaml"): """
                    database:
                      sql_server:
                        host: db-yaml-host
                """,
                os.path.join("config", "ollama.yaml"): """
                    ollama:
                      base_url: http://ollama-yaml:11434
                """,
                os.path.join("config", "rag.yaml"): """
                    rag:
                      vector_store:
                        collection_name: rag-yaml-collection
                """,
                os.path.join("config", "logging.yaml"): """
                    logging:
                      version: 1
                """,
                os.path.join("config", "security.yaml"): """
                    security:
                      auth:
                        enabled: true
                """,
            }

            def open_side_effect(file, mode="r", *args, **kwargs):
                content = mock_files.get(file, "")
                return mock_open(read_data=content).return_value

            with patch("builtins.open", side_effect=open_side_effect):
                config = load_config()

                assert config.database.host == "db-yaml-host"
                assert config.llm.base_url == "http://ollama-yaml:11434"
                assert config.rag.collection_name == "rag-yaml-collection"
                assert config.logging["version"] == 1
                assert config.security.auth_enabled is True
