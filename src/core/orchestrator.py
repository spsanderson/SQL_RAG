"""
RAG Orchestrator Module.

Coordinates the RAG pipeline: context retrieval, SQL generation,
validation, and execution.
"""
import time
from typing import Any, Dict, List, Optional

from ..database.query_executor import QueryExecutor
from ..llm.ollama_client import OllamaClient
from ..llm.prompt_builder import PromptBuilder
from ..llm.sql_parser import SQLParser
from ..rag.context_retriever import ContextRetriever
from ..validation import SQLValidator
from .exceptions import DatabaseError, LLMGenerationError, SecurityError
from .logger import get_logger

logger = get_logger(__name__)


class RAGOrchestrator:
    """Orchestrates the RAG flow: Retrieve -> Generate -> Validate -> Execute."""

    def __init__(
        self,
        retriever: ContextRetriever,
        llm_client: OllamaClient,
        prompt_builder: PromptBuilder,
        sql_parser: SQLParser,
        query_executor: QueryExecutor,
        validator: Optional[SQLValidator] = None,
    ):
        """
        Initialize the orchestrator.

        Args:
            retriever: Context retriever for RAG operations.
            llm_client: Client for LLM interactions.
            prompt_builder: Builds prompts for the LLM.
            sql_parser: Parses SQL from LLM responses.
            query_executor: Executes validated SQL queries.
            validator: Optional custom SQL validator. If not provided,
                       a default validator is created from the database schema.
        """
        self.retriever = retriever
        self.llm_client = llm_client
        self.prompt_builder = prompt_builder
        self.sql_parser = sql_parser
        self.query_executor = query_executor

        if validator is not None:
            self.validator = validator
        else:
            schema = self.query_executor.pool.get_adapter().get_schema()
            self.validator = SQLValidator(
                schema,
                dialect=self._resolve_validator_dialect(),
                max_rows=self._resolve_validator_max_rows(),
            )

        self._sync_executor_validator()

    def _resolve_validator_dialect(self) -> str:
        """Derive the sqlglot dialect from prompt_builder or database config."""
        pb_dialect = getattr(self.prompt_builder, "dialect", None)
        if isinstance(pb_dialect, str) and "sqlite" in pb_dialect.lower():
            return "sqlite"

        pool = getattr(self.query_executor, "pool", None)
        if pool is None:
            pool = getattr(self.query_executor, "connection_pool", None)
        config = getattr(pool, "config", None) if pool is not None else None
        db_type = getattr(config, "type", None) if config is not None else None
        if isinstance(db_type, str) and db_type.strip().lower() == "sqlite":
            return "sqlite"

        return "tsql"

    def _resolve_validator_max_rows(self) -> int:
        """Derive max_rows from database config, defaulting to 10000."""
        pool = getattr(self.query_executor, "pool", None)
        if pool is None:
            pool = getattr(self.query_executor, "connection_pool", None)
        config = getattr(pool, "config", None) if pool is not None else None
        max_rows = getattr(config, "max_rows", None) if config is not None else None
        if (
            isinstance(max_rows, int)
            and not isinstance(max_rows, bool)
            and max_rows > 0
        ):
            return max_rows
        return 10000

    def _sync_executor_validator(self) -> None:
        """Attach validator to QueryExecutor when supported (defense-in-depth)."""
        set_val_fn = getattr(type(self.query_executor), "set_validator", None)
        if callable(set_val_fn):
            set_val_fn(self.query_executor, self.validator)

    def set_validator(self, validator: SQLValidator) -> None:
        """
        Set a custom SQL validator.

        Args:
            validator: The SQL validator to use for query validation.
        """
        self.validator = validator
        self._sync_executor_validator()

    def process_query(
        self,
        user_question: str,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Process a user question and return the results.

        Args:
            user_question: The user's natural language question.
            history: Optional list of chat history messages.

        Returns:
            Dictionary containing the result with status, data, SQL,
            processing steps, and total_duration.
        """
        start_time = time.monotonic()
        result: Dict[str, Any] = {
            "question": user_question,
            "steps": [],
        }

        try:
            # 1. Retrieve Context
            context_str = self._retrieve_context(user_question, result)
            if result.get("status") == "error":
                return result

            # 2. Build Prompt
            prompt = self._build_prompt(user_question, context_str, history, result)
            if result.get("status") == "error":
                return result

            # 3. Generate and Validate SQL
            sql_query = self._generate_sql(prompt, result)
            if result.get("status") == "error":
                return result

            # 4. Execute SQL
            self._execute_sql(sql_query, result)
            return result
        finally:
            result["total_duration"] = time.monotonic() - start_time

    def _retrieve_context(
        self,
        user_question: str,
        result: Dict[str, Any],
    ) -> str:
        """Retrieve relevant context for the question."""
        retrieval_start = time.monotonic()
        try:
            documents = self.retriever.retrieve(user_question)
            context_str = self.retriever.format_context(documents)
            result["steps"].append({
                "name": "retrieval",
                "duration": time.monotonic() - retrieval_start,
                "documents_count": len(documents),
            })
            return context_str
        except Exception as e:
            logger.error("Context retrieval failed: %s", e, exc_info=True)
            result["steps"].append({
                "name": "retrieval",
                "duration": time.monotonic() - retrieval_start,
                "error": str(e),
            })
            result["status"] = "error"
            result["error"] = f"Context retrieval failed: {e}"
            return ""

    def _build_prompt(
        self,
        user_question: str,
        context_str: str,
        history: Optional[List[Dict[str, Any]]],
        result: Dict[str, Any],
    ) -> str:
        """Construct the LLM prompt safely."""
        prompt_start = time.monotonic()
        try:
            prompt = self.prompt_builder.build_prompt(
                user_question=user_question,
                context_str=context_str,
                history=history,
            )
            result["steps"].append({
                "name": "prompt_building",
                "duration": time.monotonic() - prompt_start,
            })
            return prompt
        except Exception as e:
            logger.error("Prompt building failed: %s", e, exc_info=True)
            result["steps"].append({
                "name": "prompt_building",
                "duration": time.monotonic() - prompt_start,
                "error": str(e),
            })
            result["status"] = "error"
            result["error"] = f"Prompt construction failed: {e}"
            return ""

    def _generate_sql(
        self,
        prompt: str,
        result: Dict[str, Any],
    ) -> str:
        """
        Generate and validate SQL.

        Retries only SQL parsing or security validation failures (providing the
        rejected SQL and reason in retry feedback). Does NOT retry LLM transport
        or generation errors (handled by OllamaClient) to prevent retry amplification.
        """
        max_retries = 3
        current_try = 0
        last_error: Optional[str] = None
        last_sql: Optional[str] = None
        sql_query = "NO_SQL"

        while current_try < max_retries:
            current_try += 1
            logger.info("Generation attempt %d/%d", current_try, max_retries)

            current_prompt = prompt
            if last_error:
                feedback_lines = [
                    f"\n\nPrevious attempt failed with error: {last_error}"
                ]
                if last_sql:
                    feedback_lines.append(f"Rejected SQL:\n{last_sql}")
                feedback_lines.append("Please correct the query.")
                current_prompt += "\n".join(feedback_lines)

            generation_start = time.monotonic()
            try:
                llm_response = self.llm_client.generate(current_prompt)
                result["steps"].append({
                    "name": f"generation_try_{current_try}",
                    "duration": time.monotonic() - generation_start,
                    "model": llm_response.model,
                })
            except LLMGenerationError as e:
                logger.warning(
                    "LLM generation failed on attempt %d: %s",
                    current_try,
                    e,
                )
                result["steps"].append({
                    "name": f"generation_try_{current_try}",
                    "duration": time.monotonic() - generation_start,
                    "error": str(e),
                })
                result["status"] = "error"
                result["error"] = f"Generation failed: {e}"
                return "NO_SQL"
            except Exception as e:
                logger.error(
                    "Unexpected generation error on attempt %d: %s",
                    current_try,
                    e,
                    exc_info=True,
                )
                result["steps"].append({
                    "name": f"generation_try_{current_try}",
                    "duration": time.monotonic() - generation_start,
                    "error": str(e),
                })
                result["status"] = "error"
                result["error"] = f"Unexpected error: {e}"
                return "NO_SQL"

            candidate_sql: Optional[str] = None
            try:
                candidate_sql = self.sql_parser.parse(llm_response.content)
                logger.debug("Parsed SQL candidate: %s", candidate_sql)

                if candidate_sql.upper() == "NO_SQL":
                    sql_query = "NO_SQL"
                    result["generated_sql"] = "NO_SQL"
                    break

                # Validate SQL BEFORE storing generated_sql in result
                self._validate_sql(candidate_sql)
                sql_query = candidate_sql
                result["generated_sql"] = sql_query
                break

            except (SecurityError, ValueError) as e:
                logger.warning(
                    "SQL validation/parsing failed on attempt %d: %s",
                    current_try,
                    e,
                )
                last_error = str(e)
                last_sql = candidate_sql
                if current_try == max_retries:
                    result["status"] = "error"
                    prefix = (
                        f"Security Violation after {max_retries} attempts"
                        if isinstance(e, SecurityError)
                        else f"SQL parsing failed after {max_retries} attempts"
                    )
                    result["error"] = f"{prefix}: {e}"
                    return "NO_SQL"

            except Exception as e:
                logger.error(
                    "Unexpected validation error on attempt %d: %s",
                    current_try,
                    e,
                    exc_info=True,
                )
                result["status"] = "error"
                result["error"] = f"Unexpected error: {e}"
                return "NO_SQL"

        return sql_query

    def _validate_sql(self, sql_query: str) -> None:
        """Validate SQL query against security rules and schema."""
        validate_fn = getattr(type(self.validator), "validate", None)
        if callable(validate_fn):
            validate_fn(self.validator, sql_query)
        else:
            self.validator.validate_query(sql_query)
            self.validator.validate_schema(sql_query)
            self.validator.validate_columns(sql_query)
            self.validator.validate_complexity(sql_query)
            self.validator.enforce_result_limit(sql_query)

    def _execute_sql(self, sql_query: str, result: Dict[str, Any]) -> None:
        """Execute the SQL query and populate the result."""
        if sql_query.upper() == "NO_SQL":
            result["status"] = "no_sql_generated"
            result["data"] = None
            return

        execution_start = time.monotonic()
        try:
            query_result = self.query_executor.execute(sql_query)
            result["status"] = "success"
            result["data"] = {
                "columns": query_result.columns,
                "rows": query_result.rows,
                "row_count": query_result.row_count,
                "truncated": bool(getattr(query_result, "truncated", False)),
            }
            result["steps"].append({
                "name": "execution",
                "duration": time.monotonic() - execution_start,
            })
        except DatabaseError as e:
            logger.error("Query execution failed: %s", e)
            result["status"] = "error"
            result["error"] = str(e)
            result["steps"].append({
                "name": "execution",
                "duration": time.monotonic() - execution_start,
                "error": str(e),
            })
        except Exception as e:
            logger.error(
                "Unexpected execution error: %s", e, exc_info=True
            )
            result["status"] = "error"
            result["error"] = str(e)
            result["steps"].append({
                "name": "execution",
                "duration": time.monotonic() - execution_start,
                "error": str(e),
            })
