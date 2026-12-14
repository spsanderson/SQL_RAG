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
from src.database.connection_pool import ConnectionPool
from src.database.query_executor import QueryExecutor
from src.llm.ollama_client import OllamaClient
from src.llm.prompt_builder import PromptBuilder
from src.llm.sql_parser import SQLParser
from src.rag.context_retriever import ContextRetriever
from src.rag.embedding_service import EmbeddingService
from src.rag.vector_store import VectorStore

logger = get_logger(__name__)

MAX_HISTORY_MESSAGES = 20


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
        )
    except SQLRAGException as e:
        logger.error("Service initialization failed: %s", e)
        print(f"Service initialization failed: {e}")
        if pool is not None:
            pool.dispose()
        sys.exit(1)
    except Exception as e:
        logger.error("Unexpected initialization error: %s", e, exc_info=True)
        print(f"Unexpected initialization error: {e}")
        if pool is not None:
            pool.dispose()
        sys.exit(1)

    logger.info("Initialization Complete!")
    print("\nInitialization Complete!")
    print("Enter your question (or 'exit' to quit):")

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

                print("Processing...")
                logger.debug("Processing query: %s", user_input)
                result = orchestrator.process_query(
                    user_input, history=list(history)
                )

                print("\n--- Result ---")
                if result.get("status") == "success":
                    data = result["data"]
                    print(f"Row Count: {data['row_count']}")
                    print(f"Columns: {data['columns']}")
                    print("Rows:")
                    for row in data["rows"]:
                        print(row)
                    sql = result.get("generated_sql") or ""
                    assistant_content = (
                        f"Executed query returning {data['row_count']} rows.\nSQL: {sql}"
                        if sql
                        else f"Executed query returning {data['row_count']} rows."
                    )
                    history.append({"role": "user", "content": user_input})
                    history.append(
                        {"role": "assistant", "content": assistant_content}
                    )
                    if len(history) > MAX_HISTORY_MESSAGES:
                        history = history[-MAX_HISTORY_MESSAGES:]
                elif result.get("status") == "no_sql_generated":
                    print("Could not generate a SQL query for this question.")
                    history.append({"role": "user", "content": user_input})
                    history.append({
                        "role": "assistant",
                        "content": "Could not generate a SQL query for this question.",
                    })
                    if len(history) > MAX_HISTORY_MESSAGES:
                        history = history[-MAX_HISTORY_MESSAGES:]
                else:
                    print(f"Error: {result.get('error')}")

                print(f"\nGenerated SQL: {result.get('generated_sql')}")
                print("\nSteps:")
                for step in result.get("steps", []):
                    print(f"- {step['name']}: {step['duration']:.2f}s")

            except (KeyboardInterrupt, EOFError):
                break
            except SQLRAGException as e:
                logger.error("Application error: %s", e)
                print(f"Error: {e}")
            except Exception as e:
                logger.error("An unexpected error occurred: %s", e, exc_info=True)
                print(f"An unexpected error occurred: {e}")
    finally:
        if pool is not None:
            pool.dispose()

    print("\nGoodbye!")


if __name__ == "__main__":
    main()
