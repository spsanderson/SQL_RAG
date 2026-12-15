"""
SQL RAG Application Entry Point.
"""
import os
import sys
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

# Add project root to path when executed directly as `python src/main.py`
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.append(_PROJECT_ROOT)

from src.core.config import load_config
from src.core.exceptions import ConfigurationError, SQLRAGException
from src.core.logger import configure_logging, get_logger, setup_logging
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

logger = get_logger(__name__)

MAX_HISTORY_MESSAGES = 20


def _format_cli_fallback_answer(
    data: Dict[str, Any], summary_stats: Optional[Dict[str, Any]] = None
) -> str:
    """Format a deterministic plain-English fallback summary for CLI output."""
    stats = (
        summary_stats
        if isinstance(summary_stats, dict)
        else RAGOrchestrator.compute_summary_stats(data)
    )
    row_count = stats.get("row_count", data.get("row_count", 0))
    col_count = stats.get("column_count", len(data.get("columns") or []))
    columns = list(data.get("columns") or [])

    if row_count == 0:
        return "The query completed successfully and returned 0 rows."
    if "scalar_value" in stats:
        col_name = columns[0] if columns else "value"
        return f"The query returned 1 row with {col_name} = {stats['scalar_value']}."

    msg = f"The query returned {row_count} row(s) across {col_count} column(s)."
    if stats.get("truncated"):
        msg += " Results were truncated at the maximum row limit."
    return msg


def main() -> None:
    """Main CLI application loop."""
    load_dotenv()
    setup_logging()
    logger.info("Initializing SQL RAG Application...")
    print("Initializing SQL RAG Application...")

    # Load configurations
    try:
        config_path = (
            "config/config.yaml" if os.path.exists("config/config.yaml") else None
        )
        app_config = load_config(config_path)
    except ConfigurationError as e:
        logger.error("Startup failed: %s", e)
        print(f"Startup failed: {e}")
        sys.exit(1)
    except Exception as e:
        logger.error("Unexpected startup error: %s", e, exc_info=True)
        print(f"Unexpected startup error: {e}")
        sys.exit(1)

    db_config = app_config.database
    llm_config = app_config.llm
    rag_config = app_config.rag

    # Re-configure logging with loaded settings
    if app_config.logging:
        configure_logging(app_config.logging)
        logger.info("Logging configured from settings.")

    pool: Optional[ConnectionPool] = None
    try:
        # Initialize Services
        logger.info("Setting up Database connection...")
        print("Setting up Database connection...")
        pool = ConnectionPool(db_config)
        query_executor = QueryExecutor(pool)
        schema_cache_ttl = (
            db_config.schema_cache_ttl if db_config.schema_cache_enabled else 0.0
        )
        schema_loader = SchemaLoader(pool, cache_ttl=schema_cache_ttl)
        query_cache = QueryResultCache(
            enabled=app_config.cache.enabled,
            ttl_seconds=app_config.cache.ttl_seconds,
            max_entries=app_config.cache.max_entries,
        )

        logger.info("Setting up LLM client...")
        print("Setting up LLM client...")
        OllamaClient.ensure_service_running(llm_config)
        llm_client = OllamaClient(llm_config)
        dialect = "SQLite" if db_config.type.lower() == "sqlite" else "T-SQL"
        prompt_builder = PromptBuilder(dialect=dialect)
        sql_parser = SQLParser()

        logger.info("Setting up RAG module...")
        print("Setting up RAG module...")
        embedding_service = EmbeddingService(rag_config)
        vector_store = VectorStore(rag_config, embedding_service)
        context_retriever = ContextRetriever(rag_config, vector_store)

        # Initialize Orchestrator
        orchestrator = RAGOrchestrator(
            retriever=context_retriever,
            llm_client=llm_client,
            prompt_builder=prompt_builder,
            sql_parser=sql_parser,
            query_executor=query_executor,
            schema_loader=schema_loader,
            query_cache=query_cache,
        )
    except SQLRAGException as e:
        safe_init = sanitize_error_message(e, context="init")
        logger.error("Service initialization failed (%s): %s", type(e).__name__, safe_init)
        print(f"Service initialization failed: {safe_init}")
        if pool is not None:
            pool.dispose()
        sys.exit(1)
    except Exception as e:
        safe_init = sanitize_error_message(e, context="init")
        logger.error(
            "Unexpected initialization error (%s): %s", type(e).__name__, safe_init
        )
        print(f"Unexpected initialization error: {safe_init}")
        if pool is not None:
            pool.dispose()
        sys.exit(1)

    logger.info("Initialization Complete!")
    print("\nInitialization Complete!")
    print("Enter your question (prefix with '/live ' to bypass cache, or 'exit' to quit):")

    history: List[Dict[str, Any]] = []

    try:
        while True:
            try:
                raw_input = input("\n> ")
                user_input = raw_input.strip()
                if user_input.lower() in ("exit", "quit"):
                    break

                if not user_input:
                    continue

                bypass_cache = False
                query_text = user_input
                if user_input.lower() == "/live":
                    print("Please provide a question after /live.")
                    continue
                if user_input.lower().startswith("/live "):
                    bypass_cache = True
                    query_text = user_input[5:].strip()
                    if not query_text:
                        print("Please provide a question after /live.")
                        continue

                print("Processing...")
                logger.debug(
                    "Processing query (length=%d, bypass_cache=%s)",
                    len(query_text),
                    bypass_cache,
                )
                if bypass_cache:
                    result = orchestrator.process_query(
                        query_text, history=list(history), bypass_cache=True
                    )
                else:
                    result = orchestrator.process_query(
                        query_text, history=list(history)
                    )

                print("\n--- Result ---")
                if result.get("status") == "success":
                    data = result["data"]
                    raw_answer = result.get("answer")
                    if isinstance(raw_answer, str) and raw_answer.strip():
                        answer_text = raw_answer.strip()
                    else:
                        answer_text = _format_cli_fallback_answer(
                            data, result.get("summary_stats")
                        )
                    print(f"Answer: {answer_text}")
                    cached_label = " (cached)" if result.get("cached") else ""
                    print(f"Row Count: {data['row_count']}{cached_label}")
                    if data.get("truncated"):
                        print("Note: Results were truncated to the maximum row limit.")
                    print(f"Columns: {data['columns']}")
                    print("Rows:")
                    for row in data["rows"]:
                        print(row)
                    sql = result.get("generated_sql") or ""
                    assistant_content = (
                        f"{answer_text}\nSQL: {sql}" if sql else answer_text
                    )
                    history.append({"role": "user", "content": query_text})
                    history.append(
                        {"role": "assistant", "content": assistant_content}
                    )
                    if len(history) > MAX_HISTORY_MESSAGES:
                        history = history[-MAX_HISTORY_MESSAGES:]
                    if sql:
                        print(f"\nGenerated SQL: {sql}")
                elif result.get("status") == "no_sql_generated":
                    print("Could not generate a SQL query for this question.")
                    history.append({"role": "user", "content": query_text})
                    history.append({
                        "role": "assistant",
                        "content": "Could not generate a SQL query for this question.",
                    })
                    if len(history) > MAX_HISTORY_MESSAGES:
                        history = history[-MAX_HISTORY_MESSAGES:]
                    print(f"\nGenerated SQL: {result.get('generated_sql')}")
                else:
                    raw_error = result.get("error")
                    safe_error = sanitize_error_message(raw_error)
                    err_type = (
                        type(raw_error).__name__
                        if isinstance(raw_error, Exception)
                        else "query_error"
                    )
                    logger.error("Query failed (%s): %s", err_type, safe_error)
                    print(f"Error: {safe_error}")

                print("\nSteps:")
                for step in result.get("steps", []):
                    print(f"- {step['name']}: {step['duration']:.2f}s")

            except (KeyboardInterrupt, EOFError):
                break
            except SQLRAGException as e:
                safe_error = sanitize_error_message(e)
                logger.error(
                    "Application error (%s): %s", type(e).__name__, safe_error
                )
                print(f"Error: {safe_error}")
            except Exception as e:
                safe_error = sanitize_error_message(e)
                logger.error(
                    "Unexpected query error (%s): %s", type(e).__name__, safe_error
                )
                print(f"Error: {safe_error}")
    finally:
        if pool is not None:
            pool.dispose()

    print("\nGoodbye!")


if __name__ == "__main__":
    main()
