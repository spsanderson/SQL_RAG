"""
Configuration Management Module.

Handles loading and validation of application configuration from YAML files
and environment variables.
"""

import os
import re
from pathlib import Path
from typing import Any, Dict, Match, Optional, Type

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, SecretStr
from pydantic import ValidationError as PydanticValidationError
from pydantic import model_validator

from ..database.models import DatabaseConfig
from ..llm.models import LLMConfig
from ..rag.models import RAGConfig
from .exceptions import ConfigurationError

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _parse_bool(value: Any, name: str) -> bool:
    """Parse a boolean configuration value strictly."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off"):
            return False
    raise ConfigurationError(f"Invalid boolean value for {name}: {value!r}")


def _normalize_optional_str(value: Any) -> Optional[str]:
    """Convert blank strings to None and preserve non-empty strings."""
    if value is None:
        return None
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    text = str(value).strip()
    return text if text else None


class SecurityConfig(BaseModel):
    """Structured security, authentication, RBAC, and SQL guard settings."""

    auth_enabled: bool = Field(
        default=True,
        description="Require authentication before allowing UI access",
    )
    auth_provider: str = Field(
        default="local",
        description="Authentication provider identifier",
    )
    auth_token: Optional[SecretStr] = Field(
        default=None,
        repr=False,
        description="Bearer/static authentication token",
    )
    auth_username: Optional[str] = Field(
        default=None,
        description="Basic authentication username",
    )
    auth_password: Optional[SecretStr] = Field(
        default=None,
        repr=False,
        description="Basic authentication password",
    )
    rbac_enabled: bool = Field(
        default=True,
        description="Whether role-based access control is enabled",
    )
    default_role: str = Field(
        default="viewer",
        description="Default RBAC role assigned to authenticated users",
    )
    sql_injection: Dict[str, Any] = Field(
        default_factory=lambda: {
            "enabled": True,
            "block_drop": True,
            "block_truncate": True,
            "block_alter": True,
            "block_grant": True,
            "block_revoke": True,
        },
        description="SQL injection prevention flags",
    )

    @model_validator(mode="before")
    @classmethod
    def _flatten_nested_yaml(cls, data: Any) -> Any:
        """Accept either flat SecurityConfig fields or nested security.yaml dicts."""
        if not isinstance(data, dict):
            return data

        flat: Dict[str, Any] = dict(data)
        auth = flat.pop("auth", None)
        if isinstance(auth, dict):
            if "enabled" in auth and "auth_enabled" not in flat:
                flat["auth_enabled"] = auth["enabled"]
            if "provider" in auth and "auth_provider" not in flat:
                flat["auth_provider"] = auth["provider"]
            if "token" in auth and "auth_token" not in flat:
                flat["auth_token"] = auth["token"]
            if "username" in auth and "auth_username" not in flat:
                flat["auth_username"] = auth["username"]
            if "password" in auth and "auth_password" not in flat:
                flat["auth_password"] = auth["password"]

        rbac = flat.pop("rbac", None)
        if isinstance(rbac, dict):
            if "enabled" in rbac and "rbac_enabled" not in flat:
                flat["rbac_enabled"] = rbac["enabled"]
            if "default_role" in rbac and "default_role" not in flat:
                flat["default_role"] = rbac["default_role"]

        for field_name in ("auth_token", "auth_username", "auth_password"):
            if field_name in flat:
                flat[field_name] = _normalize_optional_str(flat[field_name])

        return flat


class CacheConfig(BaseModel):
    """Configuration for scoped TTL query result caching."""

    enabled: bool = Field(
        default=False,
        description="Enable scoped TTL query result caching",
    )
    ttl_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Cache entry time-to-live in seconds",
    )
    max_entries: int = Field(
        default=128,
        gt=0,
        description="Maximum number of cached query results",
    )


class AppConfig(BaseModel):
    """Application-wide configuration container."""

    database: DatabaseConfig
    llm: LLMConfig
    rag: RAGConfig
    logging: Dict[str, Any] = Field(default_factory=dict)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)


def _substitute_env_vars(value: Any) -> Any:
    """
    Recursively substitute environment variables in configuration values.

    Supports ``${VAR}`` and ``${VAR:default}`` (including empty defaults and
    defaults containing colons such as URLs or model tags).
    """
    if isinstance(value, str):
        pattern = r"\$\{([^}:]+)(?::([^}]*))?\}"

        def replace(match: Match[str]) -> str:
            var_name = match.group(1)
            default_value = match.group(2)
            env_val = os.getenv(var_name)
            if env_val is not None:
                return env_val
            return default_value if default_value is not None else ""

        return re.sub(pattern, replace, value)
    if isinstance(value, dict):
        return {k: _substitute_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_env_vars(v) for v in value]
    return value


def _resolve_config_dir(config_dir: str = "config") -> str:
    """Resolve config directory, falling back to project root if CWD lacks it."""
    if os.path.isdir(config_dir):
        return config_dir
    project_config = PROJECT_ROOT / config_dir
    if project_config.is_dir():
        return str(project_config)
    return config_dir


def _set_if_supported(
    target: Dict[str, Any],
    model_cls: Type[BaseModel],
    field_name: str,
    value: Any,
) -> None:
    """Assign field only when supported by the target Pydantic model."""
    if field_name in model_cls.model_fields:
        target[field_name] = value


def _load_yaml_file(config_dir: str, filename: str) -> Dict[str, Any]:
    """
    Load a YAML configuration file with environment variable substitution.

    Args:
        config_dir: Directory containing configuration files.
        filename: Name of the YAML file to load.

    Returns:
        Parsed configuration dictionary.

    Raises:
        ConfigurationError: If the file exists but cannot be loaded or is not a mapping.
    """
    path = os.path.join(config_dir, filename)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            if not isinstance(data, dict):
                raise ConfigurationError(
                    f"Invalid YAML structure in {filename}: expected mapping"
                )
            return _substitute_env_vars(data)
        except ConfigurationError:
            raise
        except (OSError, yaml.YAMLError) as e:
            raise ConfigurationError(f"Failed to load {filename}: {e}") from e
    return {}


def _load_database_config(
    config_dir: str,
    base_config: DatabaseConfig,
) -> DatabaseConfig:
    """Load database configuration from YAML file without clobbering SQLite."""
    db_yaml = _load_yaml_file(config_dir, "database.yaml")
    db_dict = base_config.model_dump()
    is_sqlite = base_config.type.lower() == "sqlite"

    if "database" in db_yaml and isinstance(db_yaml["database"], dict):
        db_data = db_yaml["database"]
        sql_conf = db_data.get("sql_server")
        if isinstance(sql_conf, dict):
            # Never overlay sql_server connection settings onto SQLite
            if not is_sqlite:
                for key in ("host", "port", "database", "username", "password"):
                    if key in sql_conf:
                        db_dict[key] = sql_conf[key]

                for opt_key in ("encrypt", "trust_server_certificate", "read_only"):
                    if opt_key in sql_conf:
                        _set_if_supported(
                            db_dict, DatabaseConfig, opt_key, sql_conf[opt_key]
                        )

                pool_conf = sql_conf.get("connection_pool")
                if isinstance(pool_conf, dict):
                    pool_mapping = {
                        "min_size": "pool_size",
                        "max_overflow": "max_overflow",
                        "timeout": "pool_timeout",
                        "pool_recycle": "pool_recycle",
                    }
                    for src, dest in pool_mapping.items():
                        if src in pool_conf:
                            db_dict[dest] = pool_conf[src]
            else:
                if "read_only" in sql_conf:
                    _set_if_supported(
                        db_dict, DatabaseConfig, "read_only", sql_conf["read_only"]
                    )

            query_conf = sql_conf.get("query")
            if isinstance(query_conf, dict):
                if "timeout" in query_conf:
                    _set_if_supported(
                        db_dict,
                        DatabaseConfig,
                        "query_timeout",
                        query_conf["timeout"],
                    )
                if "max_rows" in query_conf:
                    _set_if_supported(
                        db_dict,
                        DatabaseConfig,
                        "max_rows",
                        query_conf["max_rows"],
                    )

            schema_conf = sql_conf.get("schema")
            if isinstance(schema_conf, dict):
                if "cache_enabled" in schema_conf:
                    _set_if_supported(
                        db_dict,
                        DatabaseConfig,
                        "schema_cache_enabled",
                        schema_conf["cache_enabled"],
                    )
                if "cache_ttl" in schema_conf:
                    _set_if_supported(
                        db_dict,
                        DatabaseConfig,
                        "schema_cache_ttl",
                        schema_conf["cache_ttl"],
                    )

    # Explicit environment overrides take precedence over YAML defaults
    if not is_sqlite:
        if os.getenv("DB_HOST"):
            db_dict["host"] = os.environ["DB_HOST"]
        if os.getenv("DB_PORT"):
            db_dict["port"] = _get_db_port()
        if os.getenv("DB_NAME"):
            db_dict["database"] = os.environ["DB_NAME"]
        if os.getenv("DB_USER"):
            db_dict["username"] = os.environ["DB_USER"]
        if os.getenv("DB_PASSWORD") is not None and os.getenv("DB_PASSWORD") != "":
            db_dict["password"] = os.environ["DB_PASSWORD"]
        if os.getenv("DB_ENCRYPT"):
            _set_if_supported(
                db_dict,
                DatabaseConfig,
                "encrypt",
                _parse_bool(os.environ["DB_ENCRYPT"], "DB_ENCRYPT"),
            )
        if os.getenv("DB_TRUST_SERVER_CERTIFICATE"):
            _set_if_supported(
                db_dict,
                DatabaseConfig,
                "trust_server_certificate",
                _parse_bool(
                    os.environ["DB_TRUST_SERVER_CERTIFICATE"],
                    "DB_TRUST_SERVER_CERTIFICATE",
                ),
            )

    if os.getenv("DB_READ_ONLY"):
        _set_if_supported(
            db_dict,
            DatabaseConfig,
            "read_only",
            _parse_bool(os.environ["DB_READ_ONLY"], "DB_READ_ONLY"),
        )
    if os.getenv("DB_QUERY_TIMEOUT"):
        try:
            _set_if_supported(
                db_dict,
                DatabaseConfig,
                "query_timeout",
                int(os.environ["DB_QUERY_TIMEOUT"]),
            )
        except ValueError as e:
            raise ConfigurationError(
                f"Invalid DB_QUERY_TIMEOUT value '{os.environ['DB_QUERY_TIMEOUT']}'"
            ) from e
    if os.getenv("DB_MAX_ROWS"):
        try:
            _set_if_supported(
                db_dict,
                DatabaseConfig,
                "max_rows",
                int(os.environ["DB_MAX_ROWS"]),
            )
        except ValueError as e:
            raise ConfigurationError(
                f"Invalid DB_MAX_ROWS value '{os.environ['DB_MAX_ROWS']}'"
            ) from e

    return DatabaseConfig(**db_dict)


def _load_llm_config(config_dir: str, base_config: LLMConfig) -> LLMConfig:
    """Load LLM configuration from YAML file and environment variables."""
    llm_yaml = _load_yaml_file(config_dir, "ollama.yaml")
    llm_dict = base_config.model_dump()

    if "ollama" in llm_yaml and isinstance(llm_yaml["ollama"], dict):
        ollama_conf = llm_yaml["ollama"]

        for key in ("base_url", "timeout"):
            if key in ollama_conf:
                llm_dict[key] = ollama_conf[key]

        if "local_only" in ollama_conf:
            _set_if_supported(
                llm_dict, LLMConfig, "local_only", ollama_conf["local_only"]
            )

        model_conf = ollama_conf.get("model")
        if isinstance(model_conf, dict):
            model_mapping = {
                "name": "model_name",
                "temperature": "temperature",
                "max_tokens": "max_tokens",
                "top_p": "top_p",
            }
            for src, dest in model_mapping.items():
                if src in model_conf:
                    llm_dict[dest] = model_conf[src]
            for opt_field in ("chat_model", "use_chat", "available_models"):
                if opt_field in model_conf:
                    _set_if_supported(
                        llm_dict, LLMConfig, opt_field, model_conf[opt_field]
                    )

        retry_conf = ollama_conf.get("retry")
        if isinstance(retry_conf, dict) and "max_attempts" in retry_conf:
            llm_dict["retry_attempts"] = retry_conf["max_attempts"]

    # Explicit environment overrides take precedence over YAML defaults
    if os.getenv("OLLAMA_BASE_URL"):
        llm_dict["base_url"] = os.environ["OLLAMA_BASE_URL"]
    if os.getenv("OLLAMA_MODEL"):
        llm_dict["model_name"] = os.environ["OLLAMA_MODEL"]
    if os.getenv("OLLAMA_CHAT_MODEL"):
        _set_if_supported(
            llm_dict, LLMConfig, "chat_model", os.environ["OLLAMA_CHAT_MODEL"]
        )
    if (
        os.getenv("OLLAMA_USE_CHAT") is not None
        and os.environ["OLLAMA_USE_CHAT"].strip() != ""
    ):
        _set_if_supported(
            llm_dict,
            LLMConfig,
            "use_chat",
            _parse_bool(os.environ["OLLAMA_USE_CHAT"], "OLLAMA_USE_CHAT"),
        )
    if os.getenv("OLLAMA_TIMEOUT"):
        try:
            llm_dict["timeout"] = int(os.environ["OLLAMA_TIMEOUT"])
        except ValueError as e:
            raise ConfigurationError(
                f"Invalid OLLAMA_TIMEOUT value '{os.environ['OLLAMA_TIMEOUT']}'"
            ) from e
    if os.getenv("OLLAMA_LOCAL_ONLY"):
        _set_if_supported(
            llm_dict,
            LLMConfig,
            "local_only",
            _parse_bool(os.environ["OLLAMA_LOCAL_ONLY"], "OLLAMA_LOCAL_ONLY"),
        )

    return LLMConfig(**llm_dict)


def _load_rag_config(config_dir: str, base_config: RAGConfig) -> RAGConfig:
    """Load RAG configuration from YAML file and environment variables."""
    rag_yaml = _load_yaml_file(config_dir, "rag.yaml")
    rag_dict = base_config.model_dump()

    if "rag" in rag_yaml and isinstance(rag_yaml["rag"], dict):
        rag_data = rag_yaml["rag"]

        vs_conf = rag_data.get("vector_store")
        if isinstance(vs_conf, dict):
            for key in ("persist_directory", "collection_name"):
                if key in vs_conf:
                    rag_dict[key] = vs_conf[key]

            emb_conf = vs_conf.get("embedding")
            if isinstance(emb_conf, dict):
                rag_dict["embedding_model"] = emb_conf.get(
                    "model", rag_dict["embedding_model"]
                )
                if "batch_size" in emb_conf:
                    _set_if_supported(
                        rag_dict, RAGConfig, "batch_size", emb_conf["batch_size"]
                    )
                if "normalize" in emb_conf:
                    _set_if_supported(
                        rag_dict, RAGConfig, "normalize", emb_conf["normalize"]
                    )

            search_conf = vs_conf.get("search")
            if isinstance(search_conf, dict):
                for key in ("top_k", "similarity_threshold"):
                    if key in search_conf:
                        rag_dict[key] = search_conf[key]

        retrieval_conf = rag_data.get("retrieval")
        if isinstance(retrieval_conf, dict) and "max_context_tokens" in retrieval_conf:
            _set_if_supported(
                rag_dict,
                RAGConfig,
                "max_context_tokens",
                retrieval_conf["max_context_tokens"],
            )

    # Explicit environment overrides take precedence over YAML defaults
    if os.getenv("RAG_PERSIST_DIRECTORY"):
        rag_dict["persist_directory"] = os.environ["RAG_PERSIST_DIRECTORY"]
    if os.getenv("RAG_COLLECTION_NAME"):
        rag_dict["collection_name"] = os.environ["RAG_COLLECTION_NAME"]
    if os.getenv("RAG_EMBEDDING_MODEL"):
        rag_dict["embedding_model"] = os.environ["RAG_EMBEDDING_MODEL"]

    return RAGConfig(**rag_dict)


def _load_cache_config(config_dir: str, base_config: CacheConfig) -> CacheConfig:
    """Load query result cache configuration from database.yaml and env vars."""
    db_yaml = _load_yaml_file(config_dir, "database.yaml")
    cache_dict = base_config.model_dump()

    db_data = db_yaml.get("database")
    if isinstance(db_data, dict):
        sql_conf = db_data.get("sql_server")
        if isinstance(sql_conf, dict):
            query_conf = sql_conf.get("query")
            if isinstance(query_conf, dict):
                cache_conf = query_conf.get("cache")
                if isinstance(cache_conf, dict):
                    for key in ("enabled", "ttl_seconds", "max_entries"):
                        if key in cache_conf:
                            cache_dict[key] = cache_conf[key]

    env_enabled = os.getenv("QUERY_CACHE_ENABLED")
    if env_enabled is not None and env_enabled.strip() != "":
        cache_dict["enabled"] = _parse_bool(env_enabled, "QUERY_CACHE_ENABLED")

    env_ttl = os.getenv("QUERY_CACHE_TTL")
    if env_ttl is not None and env_ttl.strip() != "":
        try:
            cache_dict["ttl_seconds"] = float(env_ttl)
        except ValueError as e:
            raise ConfigurationError(
                f"Invalid QUERY_CACHE_TTL value '{env_ttl}'"
            ) from e

    env_max_entries = os.getenv("QUERY_CACHE_MAX_ENTRIES")
    if env_max_entries is not None and env_max_entries.strip() != "":
        try:
            cache_dict["max_entries"] = int(env_max_entries)
        except ValueError as e:
            raise ConfigurationError(
                f"Invalid QUERY_CACHE_MAX_ENTRIES value '{env_max_entries}'"
            ) from e

    return CacheConfig(**cache_dict)


def _load_security_config(config_dir: str) -> SecurityConfig:
    """Load security configuration from YAML file and environment variables."""
    security_yaml = _load_yaml_file(config_dir, "security.yaml")
    sec_raw = security_yaml.get("security", {})
    if not isinstance(sec_raw, dict):
        raise ConfigurationError("Invalid 'security' section in security.yaml")

    sec_config = SecurityConfig.model_validate(sec_raw)
    sec_dict = sec_config.model_dump()

    # Apply environment overrides
    env_token = _normalize_optional_str(
        os.getenv("APP_AUTH_TOKEN") or os.getenv("STREAMLIT_AUTH_TOKEN")
    )
    if env_token is not None:
        sec_dict["auth_token"] = env_token

    env_username = _normalize_optional_str(os.getenv("APP_AUTH_USERNAME"))
    if env_username is not None:
        sec_dict["auth_username"] = env_username

    env_password = _normalize_optional_str(os.getenv("APP_AUTH_PASSWORD"))
    if env_password is not None:
        sec_dict["auth_password"] = env_password

    env_auth_enabled = os.getenv("APP_AUTH_ENABLED")
    if env_auth_enabled is not None and env_auth_enabled.strip() != "":
        sec_dict["auth_enabled"] = _parse_bool(env_auth_enabled, "APP_AUTH_ENABLED")

    return SecurityConfig(**sec_dict)


def _apply_config_file_overrides(
    config_path: str,
    config_data: Dict[str, Any],
) -> None:
    """Apply overrides from a specific configuration file with env substitution."""
    if not os.path.exists(config_path):
        raise ConfigurationError(f"Configuration file not found: {config_path}")

    with open(config_path, "r", encoding="utf-8") as f:
        file_data = yaml.safe_load(f)

    if not file_data:
        return

    if not isinstance(file_data, dict):
        raise ConfigurationError(
            f"Invalid configuration file '{config_path}': root must be a mapping"
        )

    file_data = _substitute_env_vars(file_data)

    config_mapping = {
        "database": DatabaseConfig,
        "llm": LLMConfig,
        "rag": RAGConfig,
        "cache": CacheConfig,
    }
    for key, model_class in config_mapping.items():
        if key in file_data:
            section = file_data[key]
            if not isinstance(section, dict):
                raise ConfigurationError(
                    f"Invalid '{key}' section in '{config_path}': expected mapping"
                )
            model_dict = config_data[key].model_dump()
            model_dict.update(section)
            config_data[key] = model_class(**model_dict)

    if "logging" in file_data:
        if not isinstance(file_data["logging"], dict):
            raise ConfigurationError(
                f"Invalid 'logging' section in '{config_path}': expected mapping"
            )
        config_data["logging"] = file_data["logging"]

    if "security" in file_data:
        if not isinstance(file_data["security"], dict):
            raise ConfigurationError(
                f"Invalid 'security' section in '{config_path}': expected mapping"
            )
        merged = config_data["security"].model_dump()
        override_sec = SecurityConfig.model_validate(file_data["security"])
        for field_name in override_sec.model_fields_set:
            merged[field_name] = getattr(override_sec, field_name)
        config_data["security"] = SecurityConfig(**merged)


def _get_db_port() -> int:
    """
    Get database port from environment variable with validation.

    Returns:
        Port number as integer.

    Raises:
        ConfigurationError: If port value is not a valid integer.
    """
    port_str = os.getenv("DB_PORT", "1433")
    try:
        return int(port_str)
    except ValueError as e:
        raise ConfigurationError(
            f"Invalid DB_PORT value '{port_str}': must be an integer"
        ) from e


def load_config(config_path: Optional[str] = None) -> AppConfig:
    """
    Load configuration from YAML files and environment variables.

    Configuration is loaded from multiple sources in the following order:
    1. Base defaults from environment variables
    2. YAML files in the config/ directory (with env var substitution & env precedence)
    3. Optional override file specified by config_path (must exist if provided)

    Args:
        config_path: Optional path to a configuration override file.

    Returns:
        AppConfig object containing all configuration.

    Raises:
        ConfigurationError: If configuration is invalid or cannot be loaded.
    """
    try:
        db_config = DatabaseConfig(
            host=os.getenv("DB_HOST", "localhost"),
            port=_get_db_port(),
            database=os.getenv("DB_NAME", "MedicalDB"),
            username=os.getenv("DB_USER", "readonly_user"),
            password=os.getenv("DB_PASSWORD", ""),
            type=os.getenv("DB_TYPE", "sqlserver"),
        )

        llm_config = LLMConfig()
        rag_config = RAGConfig()
        config_dir = _resolve_config_dir("config")

        # Load from YAML files + env overrides
        db_config = _load_database_config(config_dir, db_config)
        llm_config = _load_llm_config(config_dir, llm_config)
        rag_config = _load_rag_config(config_dir, rag_config)
        logging_yaml = _load_yaml_file(config_dir, "logging.yaml")
        security_config = _load_security_config(config_dir)
        cache_config = _load_cache_config(config_dir, CacheConfig())

        config_data: Dict[str, Any] = {
            "database": db_config,
            "llm": llm_config,
            "rag": rag_config,
            "logging": logging_yaml.get("logging", {}),
            "security": security_config,
            "cache": cache_config,
        }

        # Override with specific config file if provided (fail if missing)
        if config_path is not None:
            _apply_config_file_overrides(config_path, config_data)

    except ConfigurationError:
        raise
    except (
        OSError,
        yaml.YAMLError,
        PydanticValidationError,
        TypeError,
        ValueError,
        AttributeError,
    ) as e:
        raise ConfigurationError(f"Failed to load configuration: {e}") from e

    # Final validation
    try:
        app_config = AppConfig(**config_data)

        pw = (
            app_config.database.password.get_secret_value()
            if hasattr(app_config.database.password, "get_secret_value")
            else app_config.database.password
        )
        if app_config.database.type.lower() != "sqlite" and not pw:
            raise ValueError(
                "Database password is required (DB_PASSWORD env var or config file)."
            )

        return app_config
    except Exception as e:
        raise ConfigurationError(f"Configuration validation failed: {e}") from e
