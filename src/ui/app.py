"""
SQL RAG Streamlit Application.

Provides an authenticated web-based chat interface for natural language SQL queries.
"""
import hmac
import os
import sys
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
import pandas as pd
import streamlit as st

# Add project root to path when launched via `streamlit run src/ui/app.py`
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.core.config import AppConfig, SecurityConfig, load_config
from src.core.exceptions import ConfigurationError
from src.core.logger import configure_logging, get_logger
from src.core.orchestrator import RAGOrchestrator
from src.core.query_cache import QueryResultCache
from src.core.sanitization import sanitize_error_message
from src.database.connection_pool import ConnectionPool
from src.database.query_executor import QueryExecutor
from src.database.schema_loader import SchemaLoader
from src.llm.ollama_client import OllamaClient
from src.llm.prompt_builder import PromptBuilder
from src.llm.sql_parser import SQLParser
from src.rag.context_retriever import ContextRetriever
from src.rag.embedding_service import EmbeddingService
from src.rag.vector_store import VectorStore
from src.validation.validator import SQLValidator

logger = get_logger(__name__)

MAX_HISTORY_MESSAGES = 20
MAX_STORED_MESSAGES = 50


def load_app_config() -> AppConfig:
    """Load environment variables and application configuration."""
    load_dotenv()
    config_path = (
        "config/config.yaml" if os.path.exists("config/config.yaml") else None
    )
    return load_config(config_path)


def _extract_secret(secret: Any) -> str:
    """Safely extract plaintext string from an Optional[SecretStr] or str."""
    if secret is None:
        return ""
    if hasattr(secret, "get_secret_value"):
        return str(secret.get_secret_value())
    return str(secret)


def is_auth_configured(security_config: SecurityConfig) -> bool:
    """Return True if either a token or username+password pair is configured."""
    has_token = bool(_extract_secret(security_config.auth_token))
    has_basic = bool(
        security_config.auth_username
        and _extract_secret(security_config.auth_password)
    )
    return has_token or has_basic


def verify_credentials(
    security_config: SecurityConfig,
    token: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> bool:
    """
    Verify user credentials against SecurityConfig using constant-time comparison.

    Fails closed when authentication is enabled but no credentials are configured.
    """
    if not security_config.auth_enabled:
        return True

    if not is_auth_configured(security_config):
        return False

    expected_token = _extract_secret(security_config.auth_token)
    if token is not None and expected_token:
        provided_token = token.strip()
        if provided_token and hmac.compare_digest(
            provided_token.encode("utf-8"),
            expected_token.encode("utf-8"),
        ):
            return True

    expected_password = _extract_secret(security_config.auth_password)
    if (
        username is not None
        and password is not None
        and security_config.auth_username
        and expected_password
    ):
        user_ok = hmac.compare_digest(
            username.strip().encode("utf-8"),
            security_config.auth_username.encode("utf-8"),
        )
        pass_ok = hmac.compare_digest(
            password.encode("utf-8"),
            expected_password.encode("utf-8"),
        )
        if user_ok and pass_ok:
            return True

    return False


def require_authentication(app_config: AppConfig) -> bool:
    """
    Enforce authentication gate in Streamlit before rendering the chat UI.

    Fails closed if auth is enabled and no credentials are configured.
    """
    security = app_config.security
    if not security.auth_enabled:
        return True

    if st.session_state.get("authenticated", False):
        with st.sidebar:
            role = security.default_role
            st.caption(f"Authenticated (role: {role})")
            if st.button("Logout", key="logout_button"):
                st.session_state["authenticated"] = False
                st.session_state.pop("auth_method", None)
                st.session_state.pop("auth_username", None)
                st.session_state.pop("messages", None)
                st.rerun()
        return True

    if not is_auth_configured(security):
        st.error(
            "Authentication is enabled, but no credentials are configured. "
            "Access is blocked (fail-closed)."
        )
        st.info(
            "Configure `APP_AUTH_TOKEN` (or `STREAMLIT_AUTH_TOKEN`), or set both "
            "`APP_AUTH_USERNAME` and `APP_AUTH_PASSWORD` in your environment or `.env` "
            "file, then restart the application."
        )
        st.stop()
        return False

    st.subheader("Sign In Required")
    has_token = bool(_extract_secret(security.auth_token))
    has_basic = bool(
        security.auth_username and _extract_secret(security.auth_password)
    )

    with st.form("auth_form"):
        token_input: Optional[str] = None
        username_input: Optional[str] = None
        password_input: Optional[str] = None

        if has_token:
            token_input = st.text_input("Access Token", type="password")
        if has_basic:
            if has_token:
                st.caption("Or sign in with username and password:")
            username_input = st.text_input("Username")
            password_input = st.text_input("Password", type="password")

        submitted = st.form_submit_button("Sign In")

    if submitted:
        if verify_credentials(
            security,
            token=token_input,
            username=username_input,
            password=password_input,
        ):
            st.session_state["authenticated"] = True
            is_token_login = bool(token_input and token_input.strip())
            st.session_state["auth_method"] = "token" if is_token_login else "basic"
            if is_token_login:
                st.session_state.pop("auth_username", None)
            elif username_input is not None:
                st.session_state["auth_username"] = username_input.strip()
            st.rerun()
            return True
        st.error("Invalid credentials. Please try again.")

    st.stop()
    return False


@st.cache_resource
def get_orchestrator() -> RAGOrchestrator:
    """
    Initialize and cache the RAGOrchestrator.

    Exceptions propagate intentionally so Streamlit never caches a failed ``None`` state.
    """
    app_config = load_app_config()

    db_pool = ConnectionPool(app_config.database)
    query_executor = QueryExecutor(db_pool)
    schema_cache_ttl = (
        app_config.database.schema_cache_ttl
        if app_config.database.schema_cache_enabled
        else 0.0
    )
    schema_loader = SchemaLoader(db_pool, cache_ttl=schema_cache_ttl)
    query_cache = QueryResultCache(
        enabled=app_config.cache.enabled,
        ttl_seconds=app_config.cache.ttl_seconds,
        max_entries=app_config.cache.max_entries,
    )

    llm_client = OllamaClient(app_config.llm)

    embedding_service = EmbeddingService(app_config.rag)
    vector_store = VectorStore(app_config.rag, embedding_service)
    context_retriever = ContextRetriever(app_config.rag, vector_store)

    dialect = "SQLite" if app_config.database.type.lower() == "sqlite" else "T-SQL"
    prompt_builder = PromptBuilder(dialect=dialect)
    sql_parser = SQLParser()

    validator: Optional[SQLValidator] = None
    schema_json_path = os.getenv("SCHEMA_JSON_PATH", "").strip()
    if schema_json_path:
        if not os.path.exists(schema_json_path):
            raise ConfigurationError(
                f"Configured SCHEMA_JSON_PATH does not exist: {schema_json_path}"
            )
        validator_dialect = (
            "sqlite" if app_config.database.type.lower() == "sqlite" else "tsql"
        )
        validator = SQLValidator(
            schema_json_path=schema_json_path,
            dialect=validator_dialect,
            max_rows=app_config.database.max_rows,
        )
        logger.info("Loaded schema validation from %s", schema_json_path)

    return RAGOrchestrator(
        retriever=context_retriever,
        llm_client=llm_client,
        prompt_builder=prompt_builder,
        sql_parser=sql_parser,
        query_executor=query_executor,
        validator=validator,
        schema_loader=schema_loader,
        query_cache=query_cache,
    )


def build_chat_history(
    messages: List[Dict[str, Any]],
    max_messages: int = MAX_HISTORY_MESSAGES,
) -> List[Dict[str, str]]:
    """
    Build bounded conversation history from prior messages, including generated SQL
    for assistant turns.
    """
    if max_messages <= 0:
        return []

    history: List[Dict[str, str]] = []
    for msg in messages[-max_messages:]:
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(msg.get("content") or "")
        sql = msg.get("sql")
        if role == "assistant" and sql:
            content = f"{content}\nSQL: {sql}" if content else f"SQL: {sql}"
        history.append({"role": role, "content": content})
    return history


def build_result_dataframe(data: Dict[str, Any]) -> pd.DataFrame:
    """Create a DataFrame while preserving column headers on 0-row results."""
    return pd.DataFrame(data.get("rows", []), columns=data.get("columns", []))


def display_message(message: Dict[str, Any]) -> None:
    """Display a chat message with optional metrics, data, and SQL."""
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
        if message.get("caption") and callable(getattr(st, "caption", None)):
            st.caption(message["caption"])
        if "data" in message and message["data"] is not None:
            st.dataframe(message["data"])
        if message.get("sql"):
            with st.expander("Generated SQL"):
                st.code(message["sql"], language="sql")


_QUERY_FORWARD_KEYS = ("user_id", "role", "bypass_cache", "synthesize")


def process_user_query(
    orchestrator: RAGOrchestrator,
    prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """
    Process a user query with conversation history and optional scoping flags.

    Args:
        orchestrator: RAGOrchestrator instance.
        prompt: User's natural language query.
        history: Pre-built prior chat history (must exclude the current prompt).
        **kwargs: Optional query parameters (``user_id``, ``role``,
            ``bypass_cache``, ``synthesize``) forwarded only when provided.

    Returns:
        Dictionary with response data.
    """
    if history is None:
        history = build_chat_history(st.session_state.get("messages", []))
    forward_kwargs: Dict[str, Any] = {"history": history}
    for key in _QUERY_FORWARD_KEYS:
        if key in kwargs and kwargs[key] is not None:
            forward_kwargs[key] = kwargs[key]
    return orchestrator.process_query(prompt, **forward_kwargs)


def _build_ui_deterministic_summary(
    orchestrator: RAGOrchestrator,
    result_data: Dict[str, Any],
    summary_stats: Optional[Dict[str, Any]] = None,
) -> str:
    """Build a deterministic plain-English summary without calling the LLM."""
    stats = (
        summary_stats
        if isinstance(summary_stats, dict)
        else RAGOrchestrator.compute_summary_stats(result_data)
    )
    fmt_fn = getattr(orchestrator, "_format_deterministic_summary", None)
    if callable(fmt_fn):
        candidate = fmt_fn(result_data, stats)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()

    row_count = stats.get("row_count", 0)
    col_count = stats.get("column_count", 0)
    truncated = bool(stats.get("truncated", False))
    columns = list(result_data.get("columns") or [])

    if row_count == 0:
        return "The query completed successfully and returned 0 rows."
    if "scalar_value" in stats:
        col_name = columns[0] if columns else "value"
        return f"The query returned 1 row with {col_name} = {stats['scalar_value']}."

    msg = f"The query returned {row_count} row(s) across {col_count} column(s)."
    if truncated:
        msg += " Results were truncated at the maximum row limit."
    return msg


def _format_result_caption(
    result: Dict[str, Any], result_data: Dict[str, Any]
) -> str:
    """Format compact metrics caption for query execution metadata."""
    row_count = result_data.get("row_count", len(result_data.get("rows", [])))
    parts = [f"Rows: {row_count}"]

    duration = result.get("total_duration")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        parts.append(f"Time: {duration:.2f}s")

    if result.get("cached") is True:
        parts.append("Cached result")

    if result_data.get("truncated"):
        parts.append("Truncated at row limit")

    return " | ".join(parts)


def main() -> None:
    """Main Streamlit application entry point."""
    st.set_page_config(page_title="SQL RAG Assistant", layout="wide")

    try:
        app_config = load_app_config()
        if app_config.logging:
            configure_logging(app_config.logging)
    except Exception as e:
        safe_cfg_err = sanitize_error_message(e, context="config")
        logger.error(
            "Failed to load application configuration (%s): %s",
            type(e).__name__,
            safe_cfg_err,
        )
        st.error(safe_cfg_err)
        return

    st.title("SQL RAG Assistant")

    if not require_authentication(app_config):
        return

    try:
        orchestrator = get_orchestrator()
    except Exception as e:
        safe_init_err = sanitize_error_message(e, context="init")
        logger.error(
            "Failed to initialize application (%s): %s",
            type(e).__name__,
            safe_init_err,
        )
        st.error(safe_init_err)
        return

    bypass_cache = False
    if app_config.cache.enabled:
        sidebar_ctx = getattr(st, "sidebar", None)
        if sidebar_ctx is not None and hasattr(sidebar_ctx, "__enter__"):
            with sidebar_ctx:
                toggle_fn = getattr(st, "toggle", None) or getattr(
                    st, "checkbox", None
                )
                if callable(toggle_fn):
                    raw_toggle = toggle_fn(
                        "Live query (bypass cache)",
                        value=False,
                        key="bypass_cache_toggle",
                    )
                    if isinstance(raw_toggle, bool):
                        bypass_cache = raw_toggle

    # Initialize chat history
    if "messages" not in st.session_state:
        st.session_state.messages = []

    # Display existing messages
    for message in st.session_state.messages:
        display_message(message)

    # Handle new user input
    if prompt := st.chat_input("Ask a question about the data..."):
        # Build history BEFORE appending the current prompt to avoid duplication
        history = build_chat_history(st.session_state.messages)

        st.session_state.messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)

        with st.chat_message("assistant"):
            can_stream = callable(getattr(st, "write_stream", None)) and callable(
                getattr(orchestrator, "stream_answer", None)
            )
            user_id = st.session_state.get("auth_username") or (
                "__token_user__" if st.session_state.get("authenticated") else None
            )
            role = app_config.security.default_role

            query_kwargs: Dict[str, Any] = {
                "history": history,
                "role": role,
            }
            if user_id is not None:
                query_kwargs["user_id"] = user_id
            if bypass_cache:
                query_kwargs["bypass_cache"] = True
            if can_stream:
                query_kwargs["synthesize"] = False

            result: Optional[Dict[str, Any]] = None
            query_error: Optional[Exception] = None

            with st.spinner("Thinking..."):
                try:
                    result = process_user_query(orchestrator, prompt, **query_kwargs)
                except Exception as e:
                    query_error = e

            try:
                if query_error is not None:
                    raise query_error
                if result is None:
                    raise RuntimeError("No result returned from query processor.")

                if result.get("status") == "success":
                    result_data = result["data"]
                    data = build_result_dataframe(result_data)
                    generated_sql = result.get("generated_sql")

                    pre_answer = result.get("answer")
                    if isinstance(pre_answer, str) and pre_answer.strip():
                        response_text = pre_answer.strip()
                        st.markdown(response_text)
                    elif can_stream:
                        streamed = st.write_stream(
                            orchestrator.stream_answer(
                                prompt, generated_sql or "", result_data
                            )
                        )
                        if isinstance(streamed, str) and streamed.strip():
                            response_text = streamed.strip()
                        else:
                            response_text = _build_ui_deterministic_summary(
                                orchestrator,
                                result_data,
                                result.get("summary_stats"),
                            )
                            st.markdown(response_text)
                    else:
                        response_text = _build_ui_deterministic_summary(
                            orchestrator,
                            result_data,
                            result.get("summary_stats"),
                        )
                        st.markdown(response_text)

                    caption_text = _format_result_caption(result, result_data)
                    if caption_text and callable(getattr(st, "caption", None)):
                        st.caption(caption_text)

                    st.dataframe(data)
                    if result_data.get("truncated"):
                        st.info("Results were truncated to the maximum row limit.")

                    msg_record: Dict[str, Any] = {
                        "role": "assistant",
                        "content": response_text,
                        "data": data,
                        "sql": generated_sql,
                    }
                    if caption_text:
                        msg_record["caption"] = caption_text
                    st.session_state.messages.append(msg_record)

                    if generated_sql:
                        with st.expander("Generated SQL"):
                            st.code(generated_sql, language="sql")

                elif result.get("status") == "no_sql_generated":
                    response_text = (
                        "I couldn't generate a valid SQL query for your request."
                    )
                    st.markdown(response_text)
                    st.session_state.messages.append({
                        "role": "assistant",
                        "content": response_text,
                    })

                else:
                    raw_error = result.get("error")
                    safe_error = sanitize_error_message(raw_error)
                    err_type = (
                        type(raw_error).__name__
                        if isinstance(raw_error, Exception)
                        else "query_error"
                    )
                    logger.error("Query failed (%s): %s", err_type, safe_error)
                    st.error(safe_error)
                    st.session_state.messages.append({
                        "role": "assistant",
                        "content": safe_error,
                    })

            except Exception as e:
                safe_error = sanitize_error_message(e)
                logger.error("Query failed (%s): %s", type(e).__name__, safe_error)
                st.error(safe_error)
                st.session_state.messages.append({
                    "role": "assistant",
                    "content": safe_error,
                })

        if len(st.session_state.messages) > MAX_STORED_MESSAGES:
            st.session_state.messages = st.session_state.messages[
                -MAX_STORED_MESSAGES:
            ]


if __name__ == "__main__":
    main()
