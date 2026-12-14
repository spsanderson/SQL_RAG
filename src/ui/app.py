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
from src.core.exceptions import ConfigurationError, LLMGenerationError, SecurityError
from src.core.logger import configure_logging, get_logger
from src.core.orchestrator import RAGOrchestrator
from src.database.connection_pool import ConnectionPool
from src.database.query_executor import QueryExecutor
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
            st.session_state["auth_method"] = (
                "token" if token_input and token_input.strip() else "basic"
            )
            st.rerun()
            return True
        st.error("Invalid credentials. Please try again.")

    st.stop()
    return False


def sanitize_error_message(error: Any, context: str = "query") -> str:
    """
    Return a safe, user-facing error message without leaking internal or DB details.
    """
    if context == "config":
        return "Application configuration error. Please contact an administrator."
    if context == "init":
        return (
            "Unable to initialize the application. "
            "Please check server logs and configuration."
        )

    if isinstance(error, SecurityError):
        return (
            "Your request could not be completed because the generated query "
            "did not pass security validation. Please rephrase your question."
        )
    if isinstance(error, LLMGenerationError):
        return (
            "The language model service is currently unavailable. "
            "Please try again later."
        )

    error_text = str(error).lower() if error is not None else ""
    if "security violation" in error_text:
        return (
            "Your request could not be completed because the generated query "
            "did not pass security validation. Please rephrase your question."
        )
    if "generation failed" in error_text:
        return (
            "The language model service is currently unavailable. "
            "Please try again later."
        )

    return (
        "Unable to process your request right now. "
        "Please try again or contact an administrator."
    )


@st.cache_resource
def get_orchestrator() -> RAGOrchestrator:
    """
    Initialize and cache the RAGOrchestrator.

    Exceptions propagate intentionally so Streamlit never caches a failed ``None`` state.
    """
    app_config = load_app_config()

    db_pool = ConnectionPool(app_config.database)
    query_executor = QueryExecutor(db_pool)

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
    """Display a chat message with optional data and SQL."""
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
        if "data" in message and message["data"] is not None:
            st.dataframe(message["data"])
        if message.get("sql"):
            with st.expander("Generated SQL"):
                st.code(message["sql"], language="sql")


def process_user_query(
    orchestrator: RAGOrchestrator,
    prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """
    Process a user query with conversation history.

    Args:
        orchestrator: RAGOrchestrator instance.
        prompt: User's natural language query.
        history: Pre-built prior chat history (must exclude the current prompt).

    Returns:
        Dictionary with response data.
    """
    if history is None:
        history = build_chat_history(st.session_state.get("messages", []))
    return orchestrator.process_query(prompt, history=history)


def main() -> None:
    """Main Streamlit application entry point."""
    st.set_page_config(page_title="SQL RAG Assistant", layout="wide")

    try:
        app_config = load_app_config()
        if app_config.logging:
            configure_logging(app_config.logging)
    except Exception as e:
        logger.error("Failed to load application configuration: %s", e, exc_info=True)
        st.error(sanitize_error_message(e, context="config"))
        return

    st.title("SQL RAG Assistant")

    if not require_authentication(app_config):
        return

    try:
        orchestrator = get_orchestrator()
    except Exception as e:
        logger.error("Failed to initialize application: %s", e, exc_info=True)
        st.error(sanitize_error_message(e, context="init"))
        return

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
            with st.spinner("Thinking..."):
                try:
                    result = process_user_query(
                        orchestrator, prompt, history=history
                    )

                    if result.get("status") == "success":
                        response_text = "Here are the results:"
                        data = build_result_dataframe(result["data"])
                        st.markdown(response_text)
                        st.dataframe(data)
                        if result["data"].get("truncated"):
                            st.info(
                                "Results were truncated to the maximum row limit."
                            )

                        generated_sql = result.get("generated_sql")
                        st.session_state.messages.append({
                            "role": "assistant",
                            "content": response_text,
                            "data": data,
                            "sql": generated_sql,
                        })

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
                        logger.error("Query failed: %s", raw_error)
                        safe_error = sanitize_error_message(raw_error)
                        st.error(safe_error)
                        st.session_state.messages.append({
                            "role": "assistant",
                            "content": safe_error,
                        })

                except Exception as e:
                    logger.error("Query processing error: %s", e, exc_info=True)
                    safe_error = sanitize_error_message(e)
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
