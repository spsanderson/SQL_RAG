"""
RAG Orchestrator Module.

Coordinates the RAG pipeline: context retrieval (or cached small-schema bypass),
SQL generation, AST validation, execution with bounded self-correction and
user/role-scoped TTL caching, and local natural-language answer synthesis.
"""
import json
import math
import re
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from ..database.models import QueryResult, SchemaElement
from ..database.query_executor import QueryExecutor
from ..database.schema_loader import SchemaLoader
from ..llm.ollama_client import OllamaClient
from ..llm.prompt_builder import PromptBuilder
from ..llm.sql_parser import SQLParser
from ..rag.context_retriever import ContextRetriever
from ..validation import SQLValidator
from .exceptions import (
    ConfigurationError,
    DatabaseError,
    LLMGenerationError,
    SecurityError,
)
from .logger import get_logger
from .query_cache import QueryResultCache
from .sanitization import redact_diagnostic_text

logger = get_logger(__name__)

_DEFAULT_SCHEMA_PREFIXES: Tuple[str, ...] = ("DBO.", "MAIN.")

_META_DB_AND_TABLES_RE = re.compile(
    r"^(?:"
    r"(?:what|which)\s+(?:are\s+(?:all\s+)?(?:the\s+)?)?"
    r"(?:available\s+|existing\s+|accessible\s+)?"
    r"(?:databases?\s+(?:and|or|/|&)\s+(?:tables?|views?)"
    r"|(?:tables?|views?)\s+(?:and|or|/|&)\s+databases?)"
    r"(?:\s+(?:(?:are\s+)?(?:available|accessible|present|configured|here|there)"
    r"|exist|exists|do\s+(?:i|we|you)\s+have"
    r"|can\s+(?:i|we)\s+(?:use|query|access|see|explore)))?"
    r"|(?:list|show|display|get|give\s+me)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?"
    r"(?:available\s+|existing\s+|accessible\s+)?"
    r"(?:databases?\s+(?:and|or|/|&)\s+(?:tables?|views?)"
    r"|(?:tables?|views?)\s+(?:and|or|/|&)\s+databases?)"
    r")$",
    re.IGNORECASE,
)

_META_TABLES_RE = re.compile(
    r"^(?:"
    r"(?:list|show|display|get|give\s+me)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?"
    r"(?:available\s+|existing\s+|accessible\s+)?(?:database\s+)?"
    r"(?:tables?\s+(?:and|or|&)\s+views?|views?\s+(?:and|or|&)\s+tables?|tables?|views?)"
    r"(?:\s+(?:in|of|from)\s+(?:this|the|my|our)?\s*(?:database|db|schema))?"
    r"|(?:what|which)\s+(?:are\s+(?:all\s+)?(?:the\s+)?)?"
    r"(?:available\s+|existing\s+|accessible\s+)?(?:database\s+)?"
    r"(?:tables?\s+(?:and|or|&)\s+views?|views?\s+(?:and|or|&)\s+tables?|tables?|views?)"
    r"(?:\s+(?:(?:are\s+)?(?:available|accessible|present|configured|here|there)"
    r"|exist|exists|do\s+(?:i|we|you)\s+have"
    r"|(?:are\s+)?in\s+(?:this|the|my|our)\s+(?:database|db|schema)"
    r"|can\s+(?:i|we)\s+(?:use|query|access|see|explore)))?"
    r"|how\s+many\s+(?:database\s+)?"
    r"(?:tables?\s+(?:and|or|&)\s+views?|views?\s+(?:and|or|&)\s+tables?|tables?|views?)"
    r"\s+(?:are\s+(?:available|there|present|in\s+(?:this|the|my|our)\s+(?:database|db|schema))"
    r"|exist|do\s+(?:i|we|you)\s+have)"
    r")$",
    re.IGNORECASE,
)

_META_DATABASES_RE = re.compile(
    r"^(?:"
    r"(?:list|show|display|get|give\s+me)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?"
    r"(?:available\s+|connected\s+|current\s+)?(?:databases?|dbs?)(?:\s+names?)?"
    r"|(?:what|which)\s+(?:are\s+(?:all\s+)?(?:the\s+)?|is\s+(?:the\s+)?)?"
    r"(?:available\s+|connected\s+|current\s+)?(?:databases?|dbs?)(?:\s+names?)?"
    r"(?:\s+(?:(?:are|is)\s+(?:available|connected|accessible|configured|this)"
    r"|exist|exists"
    r"|(?:am\s+i|are\s+we)\s+(?:connected\s+to|using)"
    r"|do\s+(?:i|we|you)\s+have"
    r"|can\s+(?:i|we)\s+(?:use|query|access|see)))?"
    r")$",
    re.IGNORECASE,
)

_META_SCHEMA_RE = re.compile(
    r"^(?:"
    r"(?:list|show|display|describe|get|inspect|give\s+me)\s+(?:me\s+)?"
    r"(?:all\s+)?(?:the\s+)?(?:available\s+|full\s+|current\s+)?"
    r"(?:(?:database|db)\s+)?schemas?"
    r"|(?:describe|inspect)\s+(?:this|the|my|our)\s+(?:database|db)"
    r"|(?:what|which)\s+(?:is\s+(?:the\s+)?|are\s+(?:the\s+)?)?"
    r"(?:(?:database|db)\s+)?schemas?"
    r"(?:\s+(?:looks?\s+like|(?:is|are)\s+available|do\s+(?:i|we|you)\s+have))?"
    r"|(?:what|which)\s+(?:tables?\s+(?:and|&)\s+columns?|columns?\s+(?:and|&)\s+tables?)"
    r"(?:\s+(?:are\s+(?:available|in\s+(?:this|the|my|our)\s+(?:database|db))"
    r"|exist|do\s+(?:i|we|you)\s+have))?"
    r"|(?:list|show|display|get)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?"
    r"(?:tables?\s+(?:and|&)\s+columns?|columns?\s+(?:and|&)\s+tables?)"
    r"|what(?:'s|\s+is)\s+in\s+(?:this|the|my|our)\s+(?:database|db)"
    r")$",
    re.IGNORECASE,
)

_META_COLUMNS_EXPLICIT_RE = re.compile(
    r"^(?:"
    r"(?:list|show|display|get|give\s+me)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?"
    r"(?:columns?|fields?|attributes?)\s+(?:in|of|for|from|on)\s+"
    r"(?:(?:the\s+)?(?:table|view)\s+|the\s+)?"
    r"(?P<t1>[\"`\[\]]?[A-Za-z_][A-Za-z0-9_.]*[\"`\[\]]?)(?:\s+(?:table|view))?"
    r"|(?:what|which)\s+(?:are\s+(?:all\s+)?(?:the\s+)?)?"
    r"(?:columns?|fields?|attributes?)\s+"
    r"(?:(?:are\s+)?(?:in|of|for|on)\s+|does\s+)"
    r"(?:(?:the\s+)?(?:table|view)\s+|the\s+)?"
    r"(?P<t2>[\"`\[\]]?[A-Za-z_][A-Za-z0-9_.]*[\"`\[\]]?)(?:\s+(?:table|view))?"
    r"(?:\s+have)?"
    r"|(?:describe|inspect)\s+(?:the\s+)?(?:table|view)\s+"
    r"(?P<t3>[\"`\[\]]?[A-Za-z_][A-Za-z0-9_.]*[\"`\[\]]?)"
    r"|(?:show|what\s+is)\s+(?:the\s+)?schema\s+(?:of|for)\s+"
    r"(?:(?:the\s+)?(?:table|view)\s+|the\s+)?"
    r"(?P<t4>[\"`\[\]]?[A-Za-z_][A-Za-z0-9_.]*[\"`\[\]]?)(?:\s+(?:table|view))?"
    r")$",
    re.IGNORECASE,
)

_META_DESCRIBE_BARE_RE = re.compile(
    r"^(?:describe|inspect)\s+(?P<table>[\"`\[\]]?[A-Za-z_][A-Za-z0-9_.]*[\"`\[\]]?)$",
    re.IGNORECASE,
)


class RAGOrchestrator:
    """Orchestrates the RAG flow: Retrieve -> Generate -> Validate -> Execute -> Synthesize."""

    def __init__(
        self,
        retriever: ContextRetriever,
        llm_client: OllamaClient,
        prompt_builder: PromptBuilder,
        sql_parser: SQLParser,
        query_executor: QueryExecutor,
        validator: Optional[SQLValidator] = None,
        schema_loader: Optional[SchemaLoader] = None,
        query_cache: Optional[QueryResultCache] = None,
        max_execution_retries: int = 3,
        synthesize_answers: bool = True,
        max_summary_rows: int = 20,
        max_summary_chars: int = 2000,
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
            schema_loader: Optional cached schema loader service.
            query_cache: Optional user/role-scoped TTL query result cache.
            max_execution_retries: Maximum DB execution attempts including initial run.
            synthesize_answers: Whether to generate plain-English answers by default.
            max_summary_rows: Maximum rows included in synthesis context.
            max_summary_chars: Maximum character budget for synthesis/hint context.
        """
        if isinstance(max_execution_retries, bool) or max_execution_retries < 1:
            raise ValueError("max_execution_retries must be at least 1.")
        if isinstance(max_summary_rows, bool) or max_summary_rows < 1:
            raise ValueError("max_summary_rows must be at least 1.")
        if isinstance(max_summary_chars, bool) or max_summary_chars < 1:
            raise ValueError("max_summary_chars must be at least 1.")

        self.retriever = retriever
        self.llm_client = llm_client
        self.prompt_builder = prompt_builder
        self.sql_parser = sql_parser
        self.query_executor = query_executor
        self.max_execution_retries = int(max_execution_retries)
        self.synthesize_answers = bool(synthesize_answers)
        self.max_summary_rows = int(max_summary_rows)
        self.max_summary_chars = int(max_summary_chars)

        pool = self._get_executor_pool()
        if schema_loader is not None:
            self.schema_loader: Optional[SchemaLoader] = schema_loader
        elif pool is not None:
            self.schema_loader = SchemaLoader(pool)
        else:
            self.schema_loader = None

        self.query_cache: QueryResultCache = (
            query_cache
            if query_cache is not None
            else QueryResultCache(enabled=False)
        )

        if validator is not None:
            self.validator = validator
        else:
            if self.schema_loader is not None:
                schema = self.schema_loader.load_schema()
            elif pool is not None:
                schema = pool.get_adapter().get_schema()
            else:
                schema = []
            self.validator = SQLValidator(
                schema,
                dialect=self._resolve_validator_dialect(),
                max_rows=self._resolve_validator_max_rows(),
            )

        self._sync_executor_validator()

    def _get_executor_pool(self) -> Optional[Any]:
        """Return pool or connection_pool from query_executor when present."""
        pool = getattr(self.query_executor, "pool", None)
        if pool is None:
            pool = getattr(self.query_executor, "connection_pool", None)
        return pool

    def _resolve_validator_dialect(self) -> str:
        """Derive the sqlglot dialect from prompt_builder or database config."""
        pb_dialect = getattr(self.prompt_builder, "dialect", None)
        if isinstance(pb_dialect, str) and "sqlite" in pb_dialect.lower():
            return "sqlite"

        pool = self._get_executor_pool()
        config = getattr(pool, "config", None) if pool is not None else None
        db_type = getattr(config, "type", None) if config is not None else None
        if isinstance(db_type, str) and db_type.strip().lower() == "sqlite":
            return "sqlite"

        return "tsql"

    def _resolve_validator_max_rows(self) -> int:
        """Derive max_rows from database config, defaulting to 10000."""
        pool = self._get_executor_pool()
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

    def _use_chat_for_sql(self) -> bool:
        """Return True only when llm_client.config.use_chat is strictly True."""
        config = getattr(self.llm_client, "config", None)
        return getattr(config, "use_chat", False) is True

    def _resolve_chat_model(self) -> Optional[str]:
        """Resolve a valid local chat model name without returning MagicMocks."""
        config = getattr(self.llm_client, "config", None)
        chat_model = getattr(config, "chat_model", None)
        if isinstance(chat_model, str) and chat_model.strip():
            return chat_model.strip()
        model_name = getattr(config, "model_name", None)
        if isinstance(model_name, str) and model_name.strip():
            return model_name.strip()
        return None

    def _invoke_sql_llm(self, prompt_text: str) -> Any:
        """Dispatch SQL generation/repair to /api/chat or /api/generate."""
        if self._use_chat_for_sql():
            return self.llm_client.chat(
                [{"role": "user", "content": prompt_text}],
                model=self._resolve_chat_model(),
            )
        return self.llm_client.generate(prompt_text)

    def _get_dialect_rules(self) -> str:
        """Safely retrieve dialect rules text from prompt_builder."""
        fn = getattr(self.prompt_builder, "get_dialect_rules", None)
        if callable(fn):
            rules = fn()
            if isinstance(rules, str) and rules.strip():
                return rules.strip()
        return ""

    @staticmethod
    def _truncate_text(text: str, max_chars: int) -> str:
        """Truncate text cleanly to fit within max_chars."""
        if len(text) <= max_chars:
            return text
        suffix = "\n... [truncated]"
        if max_chars <= len(suffix):
            return text[:max_chars]
        return text[: max_chars - len(suffix)].rstrip() + suffix

    @staticmethod
    def _normalize_metadata_question(user_question: str) -> str:
        """Normalize a user question for anchored metadata-intent matching."""
        if not isinstance(user_question, str):
            return ""
        text = re.sub(r"\s+", " ", user_question.strip())
        text = text.rstrip("?!.").strip()
        prev = None
        while prev != text:
            prev = text
            text = re.sub(
                r"^(?:please|can\s+you|could\s+you|would\s+you|tell\s+me|"
                r"let\s+me\s+know)\s+",
                "",
                text,
                flags=re.IGNORECASE,
            ).strip()
        return text

    @classmethod
    def _detect_metadata_intent(
        cls, user_question: str
    ) -> Optional[Dict[str, Any]]:
        """Detect pure schema/metadata discovery questions without false positives."""
        normalized = cls._normalize_metadata_question(user_question)
        if not normalized or len(normalized) > 160:
            return None

        if _META_DB_AND_TABLES_RE.match(normalized):
            return {"kind": "tables", "table": None, "strict_table": False}

        if _META_TABLES_RE.match(normalized):
            return {"kind": "tables", "table": None, "strict_table": False}

        if _META_DATABASES_RE.match(normalized):
            return {"kind": "databases", "table": None, "strict_table": False}

        if _META_SCHEMA_RE.match(normalized):
            return {"kind": "schema", "table": None, "strict_table": False}

        col_match = _META_COLUMNS_EXPLICIT_RE.match(normalized)
        if col_match:
            raw_table = (
                col_match.group("t1")
                or col_match.group("t2")
                or col_match.group("t3")
                or col_match.group("t4")
                or ""
            )
            cleaned_table = raw_table.strip().strip('"`[]')
            if cleaned_table:
                return {
                    "kind": "columns",
                    "table": cleaned_table,
                    "strict_table": False,
                }

        bare_match = _META_DESCRIBE_BARE_RE.match(normalized)
        if bare_match:
            cleaned_table = bare_match.group("table").strip().strip('"`[]')
            if cleaned_table:
                return {
                    "kind": "columns",
                    "table": cleaned_table,
                    "strict_table": True,
                }

        return None

    def _get_safe_database_info(self) -> Tuple[str, str]:
        """Return sanitized (database_display_name, dialect_display_name)."""
        pool = self._get_executor_pool()
        config = getattr(pool, "config", None) if pool is not None else None

        db_name = "configured database"
        raw_db = getattr(config, "database", None) if config is not None else None
        if isinstance(raw_db, str) and raw_db.strip():
            cleaned = raw_db.strip().replace("\\", "/").rstrip("/")
            basename = cleaned.rsplit("/", 1)[-1].strip()
            if basename:
                db_name = basename

        db_type = ""
        pb_dialect = getattr(self.prompt_builder, "dialect", None)
        if isinstance(pb_dialect, str) and pb_dialect.strip():
            db_type = pb_dialect.strip()
        else:
            raw_type = getattr(config, "type", None) if config is not None else None
            if isinstance(raw_type, str) and raw_type.strip():
                type_map = {
                    "sqlite": "SQLite",
                    "sqlite3": "SQLite",
                    "sqlserver": "T-SQL",
                    "mssql": "T-SQL",
                    "tsql": "T-SQL",
                    "t-sql": "T-SQL",
                    "postgresql": "PostgreSQL",
                    "postgres": "PostgreSQL",
                    "mysql": "MySQL",
                }
                db_type = type_map.get(raw_type.strip().lower(), raw_type.strip())
        if not db_type:
            db_type = "SQL"

        return db_name, db_type

    @staticmethod
    def _table_key_variants(name: str) -> List[str]:
        """Generate uppercase key variants handling default DBO./MAIN. prefixes."""
        upper = name.strip().upper()
        variants = [upper]
        for prefix in _DEFAULT_SCHEMA_PREFIXES:
            if upper.startswith(prefix):
                variants.append(upper[len(prefix) :])
            else:
                variants.append(f"{prefix}{upper}")
        return variants

    def _collect_available_schema(
        self, bypass_cache: bool = False
    ) -> Tuple[List[Dict[str, Any]], Optional[Exception]]:
        """
        Collect available tables, views, and columns enforcing validator allowlist.

        Never exposes tables or columns excluded from SQLValidator's allowlist.
        """
        entries_map: Dict[str, Dict[str, Any]] = {}
        loader_error: Optional[Exception] = None

        if self.schema_loader is not None:
            try:
                elements = (
                    self.schema_loader.load_schema(force_refresh=True)
                    if bypass_cache
                    else self.schema_loader.load_schema()
                )
                if isinstance(elements, (list, tuple)):
                    for element in elements:
                        if not isinstance(element, SchemaElement):
                            continue
                        elem_type = (element.type or "").strip().lower()
                        meta = element.metadata or {}
                        if elem_type in ("table", "view"):
                            name = element.name.strip()
                            if name:
                                entry = entries_map.setdefault(
                                    name,
                                    {
                                        "name": name,
                                        "object_type": elem_type,
                                        "columns": [],
                                    },
                                )
                                entry["object_type"] = elem_type
                        elif elem_type == "column":
                            table_name = meta.get("table")
                            if isinstance(table_name, str):
                                table_name = table_name.strip()
                            else:
                                table_name = ""
                            if not table_name and "." in element.name:
                                table_name = element.name.rsplit(".", 1)[0].strip()
                            if not table_name:
                                continue

                            obj_type = str(meta.get("object_type") or "table").lower()
                            if obj_type not in ("table", "view"):
                                obj_type = "table"
                            entry = entries_map.setdefault(
                                table_name,
                                {
                                    "name": table_name,
                                    "object_type": obj_type,
                                    "columns": [],
                                },
                            )
                            col_name = element.name.strip()
                            prefix = f"{table_name}."
                            if col_name.lower().startswith(prefix.lower()):
                                col_name = col_name[len(prefix) :]
                            elif "." in col_name:
                                col_name = col_name.rsplit(".", 1)[-1]
                            dtype = str(meta.get("dtype") or meta.get("type") or "")
                            if col_name and all(
                                existing_col != col_name
                                for existing_col, _ in entry["columns"]
                            ):
                                entry["columns"].append((col_name, dtype))
            except Exception as e:
                loader_error = e
                logger.warning(
                    "Schema inspection lookup failed (%s)", type(e).__name__
                )

        val_tables = getattr(self.validator, "table_names", None)
        val_col_map = getattr(self.validator, "column_map", None)
        schema_provided = getattr(self.validator, "_schema_provided", None)

        has_validator_tables = isinstance(
            val_tables, (set, frozenset, list, tuple)
        )
        enforce_allowlist = has_validator_tables and (
            schema_provided is True
            or (schema_provided is None and len(val_tables) > 0)
        )

        allowed_table_keys = set()
        if enforce_allowlist:
            for tbl in val_tables:
                if isinstance(tbl, str) and tbl.strip():
                    for variant in self._table_key_variants(tbl):
                        allowed_table_keys.add(variant)

        entries: List[Dict[str, Any]] = []
        if entries_map:
            for entry in entries_map.values():
                if enforce_allowlist:
                    variants = self._table_key_variants(entry["name"])
                    if not any(v in allowed_table_keys for v in variants):
                        continue
                    if isinstance(val_col_map, dict):
                        allowed_cols = None
                        for v in variants:
                            candidate_cols = val_col_map.get(v)
                            if isinstance(
                                candidate_cols, (set, frozenset, list, tuple)
                            ) and len(candidate_cols) > 0:
                                allowed_cols = {
                                    str(c).strip().upper()
                                    for c in candidate_cols
                                }
                                break
                        if allowed_cols is not None:
                            entry = {
                                "name": entry["name"],
                                "object_type": entry["object_type"],
                                "columns": [
                                    (c, dt)
                                    for c, dt in entry["columns"]
                                    if c.strip().upper() in allowed_cols
                                ],
                            }
                entries.append(entry)
        elif enforce_allowlist:
            for tbl in sorted(
                (str(t).strip() for t in val_tables if isinstance(t, str) and t.strip()),
                key=str.lower,
            ):
                cols: List[Tuple[str, str]] = []
                if isinstance(val_col_map, dict):
                    raw_cols = val_col_map.get(tbl.upper()) or val_col_map.get(tbl)
                    if isinstance(raw_cols, (set, frozenset, list, tuple)):
                        cols = [(str(c), "") for c in sorted(raw_cols, key=str.lower)]
                entries.append({
                    "name": tbl,
                    "object_type": "table",
                    "columns": cols,
                })

        return entries, loader_error

    def _try_answer_metadata_question(
        self,
        user_question: str,
        result: Dict[str, Any],
        bypass_cache: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Answer database/table/schema discovery questions directly from metadata."""
        intent = self._detect_metadata_intent(user_question)
        if intent is None:
            return None

        inspect_start = time.monotonic()
        entries, loader_error = self._collect_available_schema(
            bypass_cache=bypass_cache
        )
        if not entries and loader_error is not None:
            duration = time.monotonic() - inspect_start
            result["steps"].append({
                "name": "schema_inspection",
                "duration": duration,
                "intent": intent["kind"],
                "error_type": type(loader_error).__name__,
            })
            result["status"] = "error"
            result["error"] = (
                f"Schema inspection failed: {type(loader_error).__name__}"
            )
            return result

        db_name, db_type = self._get_safe_database_info()
        intent_kind = str(intent["kind"])

        tables = [e for e in entries if e["object_type"] == "table"]
        views = [e for e in entries if e["object_type"] == "view"]

        def _format_object_summary() -> str:
            parts: List[str] = []
            if tables:
                names = ", ".join(e["name"] for e in tables)
                parts.append(f"{len(tables)} available table(s): {names}")
            if views:
                names = ", ".join(e["name"] for e in views)
                parts.append(f"{len(views)} view(s): {names}")
            if not parts:
                return "no available tables or views"
            return " and ".join(parts)

        columns: List[str]
        rows: List[Dict[str, Any]]
        answer_text: str

        if intent_kind == "columns":
            target = str(intent["table"] or "").strip()
            target_variants = set(self._table_key_variants(target))
            matched_entry: Optional[Dict[str, Any]] = None
            for entry in entries:
                if any(
                    v in target_variants
                    for v in self._table_key_variants(entry["name"])
                ):
                    matched_entry = entry
                    break

            if matched_entry is None:
                if intent.get("strict_table"):
                    return None
                columns = ["database", "name", "type"]
                rows = [
                    {
                        "database": db_name,
                        "name": e["name"],
                        "type": e["object_type"],
                    }
                    for e in entries
                ]
                if entries:
                    avail_names = ", ".join(e["name"] for e in entries)
                    answer_text = (
                        f"Table or view '{target}' is not available in database "
                        f"'{db_name}'. Available table(s)/view(s): {avail_names}."
                    )
                else:
                    answer_text = (
                        f"Table or view '{target}' is not available in database "
                        f"'{db_name}'. No tables or views are currently available."
                    )
            else:
                columns = ["table", "column", "data_type"]
                entry_cols = matched_entry["columns"]
                rows = [
                    {
                        "table": matched_entry["name"],
                        "column": col_name,
                        "data_type": dtype,
                    }
                    for col_name, dtype in entry_cols
                ]
                obj_label = (
                    "View" if matched_entry["object_type"] == "view" else "Table"
                )
                if entry_cols:
                    col_summary = ", ".join(
                        f"{col} ({dt})" if dt else col for col, dt in entry_cols
                    )
                    answer_text = (
                        f"{obj_label} '{matched_entry['name']}' in database "
                        f"'{db_name}' has {len(entry_cols)} column(s): {col_summary}."
                    )
                else:
                    answer_text = (
                        f"{obj_label} '{matched_entry['name']}' in database "
                        f"'{db_name}' has no exposed column metadata."
                    )
        elif intent_kind == "databases":
            columns = ["database", "type", "table_count", "view_count", "tables"]
            rows = [
                {
                    "database": db_name,
                    "type": db_type,
                    "table_count": len(tables),
                    "view_count": len(views),
                    "tables": ", ".join(e["name"] for e in entries),
                }
            ]
            if entries:
                answer_text = (
                    f"Connected to database '{db_name}' ({db_type}) with "
                    f"{_format_object_summary()}."
                )
            else:
                answer_text = (
                    f"Connected to database '{db_name}' ({db_type}). "
                    "No tables or views are currently available."
                )
        elif intent_kind == "schema":
            columns = ["database", "table", "object_type", "column", "data_type"]
            rows = []
            summary_items: List[str] = []
            for entry in entries:
                entry_cols = entry["columns"]
                summary_items.append(
                    f"{entry['name']} ({len(entry_cols)} column(s))"
                )
                if entry_cols:
                    for col_name, dtype in entry_cols:
                        rows.append({
                            "database": db_name,
                            "table": entry["name"],
                            "object_type": entry["object_type"],
                            "column": col_name,
                            "data_type": dtype,
                        })
                else:
                    rows.append({
                        "database": db_name,
                        "table": entry["name"],
                        "object_type": entry["object_type"],
                        "column": "",
                        "data_type": "",
                    })
            if entries:
                answer_text = (
                    f"Database '{db_name}' ({db_type}) schema includes "
                    f"{len(entries)} object(s): {', '.join(summary_items)}."
                )
            else:
                answer_text = (
                    f"Database '{db_name}' ({db_type}) has no available tables "
                    "or views in the schema."
                )
        else:  # "tables"
            columns = ["database", "name", "type", "column_count", "columns"]
            rows = [
                {
                    "database": db_name,
                    "name": entry["name"],
                    "type": entry["object_type"],
                    "column_count": len(entry["columns"]),
                    "columns": ", ".join(col for col, _ in entry["columns"]),
                }
                for entry in entries
            ]
            if entries:
                answer_text = (
                    f"Database '{db_name}' ({db_type}) has "
                    f"{_format_object_summary()}."
                )
            else:
                answer_text = (
                    f"Connected to database '{db_name}' ({db_type}). "
                    "No tables or views are currently available."
                )

        duration = time.monotonic() - inspect_start
        result["steps"].append({
            "name": "schema_inspection",
            "duration": duration,
            "intent": intent_kind,
        })
        result["status"] = "success"
        result["generated_sql"] = None
        result["metadata_response"] = True
        result["data"] = {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "execution_time": duration,
            "truncated": False,
        }
        result["summary_stats"] = self.compute_summary_stats(result["data"])
        result["answer"] = answer_text
        return result

    def process_query(
        self,
        user_question: str,
        history: Optional[List[Dict[str, Any]]] = None,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        bypass_cache: bool = False,
        synthesize: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Process a user question and return the results.

        Args:
            user_question: The user's natural language question.
            history: Optional list of chat history messages.
            user_id: Optional authenticated user identifier for cache scoping.
            role: Optional user role for cache scoping.
            bypass_cache: When True, skip cache lookup and storage.
            synthesize: Optional per-query override for NL answer synthesis.

        Returns:
            Dictionary containing the result with status, data, SQL,
            cached flag, summary_stats, optional answer, steps, and total_duration.
        """
        start_time = time.monotonic()
        result: Dict[str, Any] = {
            "question": user_question,
            "steps": [],
            "cached": False,
        }

        try:
            # 0. Handle safe schema/metadata discovery questions directly
            metadata_result = self._try_answer_metadata_question(
                user_question,
                result,
                bypass_cache=bypass_cache,
            )
            if metadata_result is not None:
                return metadata_result

            # 1. Retrieve Context (or bypass RAG via cached small schema)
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

            # 4. Execute SQL (with cache check and bounded self-correction)
            self._execute_sql(
                sql_query,
                result,
                prompt=prompt,
                user_id=user_id,
                role=role,
                bypass_cache=bypass_cache,
            )

            # 5. Summary stats and optional local NL answer synthesis
            if result.get("status") == "success" and isinstance(
                result.get("data"), dict
            ):
                data = result["data"]
                result["summary_stats"] = self.compute_summary_stats(data)
                should_synthesize = (
                    self.synthesize_answers if synthesize is None else bool(synthesize)
                )
                if should_synthesize:
                    executed_sql = str(result.get("generated_sql") or sql_query)
                    result["answer"] = self.synthesize_answer(
                        user_question, executed_sql, data
                    )

            return result
        finally:
            result["total_duration"] = time.monotonic() - start_time

    def _retrieve_context(
        self,
        user_question: str,
        result: Dict[str, Any],
    ) -> str:
        """Retrieve relevant context, bypassing RAG when cached schema fits budget."""
        retrieval_start = time.monotonic()

        if self.schema_loader is not None:
            try:
                schema_elements = self.schema_loader.load_schema()
                if isinstance(schema_elements, (list, tuple)) and schema_elements:
                    elem_list = list(schema_elements)
                    format_fn = getattr(self.prompt_builder, "format_schema", None)
                    if callable(format_fn):
                        formatted = format_fn(elem_list)
                    else:
                        private_fmt = getattr(
                            self.prompt_builder, "_format_schema", None
                        )
                        formatted = (
                            private_fmt(elem_list) if callable(private_fmt) else ""
                        )

                    max_chars = getattr(self.prompt_builder, "max_context_chars", None)
                    if (
                        isinstance(max_chars, int)
                        and not isinstance(max_chars, bool)
                        and max_chars > 0
                        and isinstance(formatted, str)
                        and formatted.strip()
                        and len(formatted) <= max_chars
                    ):
                        result["steps"].append({
                            "name": "retrieval",
                            "duration": time.monotonic() - retrieval_start,
                            "source": "schema_cache",
                            "bypassed_rag": True,
                            "elements_count": len(elem_list),
                        })
                        return formatted
            except Exception as e:
                logger.warning(
                    "Schema cache lookup failed (%s); falling back to RAG retrieval.",
                    type(e).__name__,
                )

        try:
            documents = self.retriever.retrieve(user_question)
            context_str = self.retriever.format_context(documents)
            result["steps"].append({
                "name": "retrieval",
                "duration": time.monotonic() - retrieval_start,
                "documents_count": len(documents),
                "source": "rag",
                "bypassed_rag": False,
            })
            return context_str
        except Exception as e:
            logger.error("Context retrieval failed (%s)", type(e).__name__)
            result["steps"].append({
                "name": "retrieval",
                "duration": time.monotonic() - retrieval_start,
                "error_type": type(e).__name__,
            })
            result["status"] = "error"
            result["error"] = f"Context retrieval failed: {type(e).__name__}"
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
            logger.error("Prompt building failed (%s)", type(e).__name__)
            result["steps"].append({
                "name": "prompt_building",
                "duration": time.monotonic() - prompt_start,
                "error_type": type(e).__name__,
            })
            result["status"] = "error"
            result["error"] = f"Prompt construction failed: {type(e).__name__}"
            return ""

    def _load_schema_column_index(
        self,
    ) -> Tuple[Dict[str, List[str]], Dict[str, str]]:
        """
        Build table -> formatted column list and uppercase lookup map.

        Primary source is SchemaLoader; secondary fallback is SQLValidator's
        column_map and table_names.
        """
        table_columns: Dict[str, List[str]] = {}

        if self.schema_loader is not None:
            try:
                elements = self.schema_loader.load_schema()
                if isinstance(elements, (list, tuple)):
                    for element in elements:
                        if not isinstance(element, SchemaElement):
                            continue
                        elem_type = (element.type or "").strip().lower()
                        meta = element.metadata or {}
                        if elem_type in ("table", "view"):
                            name = element.name.strip()
                            if name:
                                table_columns.setdefault(name, [])
                        elif elem_type == "column":
                            table_name = meta.get("table")
                            if isinstance(table_name, str):
                                table_name = table_name.strip()
                            else:
                                table_name = ""
                            if not table_name and "." in element.name:
                                table_name = element.name.rsplit(".", 1)[0].strip()
                            if not table_name:
                                continue

                            cols = table_columns.setdefault(table_name, [])
                            col_name = element.name.strip()
                            prefix = f"{table_name}."
                            if col_name.lower().startswith(prefix.lower()):
                                col_name = col_name[len(prefix) :]
                            elif "." in col_name:
                                col_name = col_name.rsplit(".", 1)[-1]

                            dtype = meta.get("dtype") or meta.get("type")
                            col_label = (
                                f"{col_name} ({dtype})" if dtype else col_name
                            )
                            if col_name and col_label not in cols:
                                cols.append(col_label)
            except Exception as e:
                logger.warning(
                    "Schema lookup for retry hints failed (%s)", type(e).__name__
                )

        if not table_columns and self.validator is not None:
            col_map = getattr(self.validator, "column_map", None)
            if isinstance(col_map, dict):
                for tbl, cols in col_map.items():
                    if isinstance(tbl, str) and tbl.strip():
                        col_list = (
                            sorted(str(c) for c in cols)
                            if isinstance(cols, (set, list, tuple))
                            else []
                        )
                        table_columns[tbl.strip()] = col_list
            tbl_names = getattr(self.validator, "table_names", None)
            if isinstance(tbl_names, (set, list, tuple)):
                for tbl in tbl_names:
                    if isinstance(tbl, str) and tbl.strip():
                        table_columns.setdefault(tbl.strip(), [])

        canonical_to_display: Dict[str, str] = {}
        for display_name in table_columns:
            upper = display_name.strip().upper()
            canonical_to_display[upper] = display_name
            for prefix in _DEFAULT_SCHEMA_PREFIXES:
                if upper.startswith(prefix):
                    canonical_to_display.setdefault(
                        upper[len(prefix) :], display_name
                    )

        return table_columns, canonical_to_display

    def _extract_referenced_tables(
        self,
        candidate_sql: Optional[str],
        canonical_to_display: Dict[str, str],
    ) -> List[str]:
        """Extract matching table display names from SQL via AST with regex fallback."""
        if not candidate_sql or not canonical_to_display:
            return []

        matched: List[str] = []
        seen = set()

        def _add_match(display_name: str) -> None:
            if display_name not in seen:
                seen.add(display_name)
                matched.append(display_name)

        try:
            parsed = sqlglot.parse_one(
                candidate_sql, read=self._resolve_validator_dialect()
            )
            if parsed is not None:
                cte_names = {
                    (cte.alias_or_name or "").strip().upper()
                    for cte in parsed.find_all(exp.CTE)
                    if cte.alias_or_name
                }
                for tbl_node in parsed.find_all(exp.Table):
                    tname = (tbl_node.name or "").strip().upper()
                    db_name = (tbl_node.db or "").strip().upper()
                    if not tname:
                        continue
                    if not db_name and tname in cte_names:
                        continue

                    candidates: List[str] = []
                    if db_name:
                        candidates.append(f"{db_name}.{tname}")
                        if db_name in ("DBO", "MAIN"):
                            candidates.append(tname)
                    else:
                        candidates.append(tname)
                        candidates.append(f"DBO.{tname}")
                        candidates.append(f"MAIN.{tname}")

                    for cand in candidates:
                        if cand in canonical_to_display:
                            _add_match(canonical_to_display[cand])
                            break
        except (SqlglotError, ValueError, TypeError):
            pass

        if not matched:
            for upper_key, display_name in canonical_to_display.items():
                if re.search(
                    r"(?i)\b" + re.escape(upper_key) + r"\b", candidate_sql
                ):
                    _add_match(display_name)

        return matched

    @staticmethod
    def _inject_retry_feedback(base_prompt: str, feedback: str) -> str:
        """
        Insert retry or repair feedback immediately before '### SQL Query'.

        Keeps prompts ending with '### SQL Query\\n' so completion models such
        as sqlcoder:7b generate SQL directly instead of emitting empty EOS output.
        """
        marker = "### SQL Query"
        cleaned_feedback = feedback.strip()
        if not cleaned_feedback:
            return base_prompt

        idx = base_prompt.rfind(marker)
        if idx != -1 and not base_prompt[idx + len(marker) :].strip():
            prefix = base_prompt[:idx].rstrip()
            return f"{prefix}\n\n{cleaned_feedback}\n\n{marker}\n"

        return f"{base_prompt.rstrip()}\n\n{cleaned_feedback}\n\n{marker}\n"

    @staticmethod
    def _extract_invalid_column_name(error_msg: str) -> Optional[str]:
        """Extract the bare column name from an invalid-column SecurityError."""
        match = re.search(
            r"invalid column:\s*(?:[^\s.,;]+\.)?([^\s.,;()]+)",
            error_msg or "",
            re.IGNORECASE,
        )
        if not match:
            return None
        col_name = match.group(1).strip().strip('"`[]\'')
        return col_name or None

    def _build_schema_retry_hint(
        self, candidate_sql: Optional[str], error_msg: str
    ) -> str:
        """Build bounded exact column/table hints on invalid-table/column SecurityError."""
        msg = (error_msg or "").lower()
        if not ("invalid" in msg and ("table" in msg or "column" in msg)):
            return ""

        table_columns, canonical_to_display = self._load_schema_column_index()
        if not table_columns:
            return ""

        matched_tables = self._extract_referenced_tables(
            candidate_sql, canonical_to_display
        )
        hint_lines: List[str] = []

        if "table" in msg or not matched_tables:
            available = ", ".join(table_columns.keys())
            hint_lines.append(f"Available tables: {available}")

        tables_to_describe: List[str] = list(matched_tables)
        if "column" in msg:
            invalid_col = self._extract_invalid_column_name(error_msg)
            if invalid_col:
                target_upper = invalid_col.upper()
                owning_tables: List[str] = []
                for tbl_name, cols in table_columns.items():
                    for col_label in cols:
                        bare_col = col_label.split(" (", 1)[0].strip().upper()
                        if bare_col == target_upper:
                            owning_tables.append(tbl_name)
                            break
                if owning_tables:
                    hint_lines.append(
                        f"Column '{invalid_col}' exists in table(s): "
                        f"{', '.join(owning_tables)}"
                    )
                    for owner in owning_tables:
                        if owner not in tables_to_describe:
                            tables_to_describe.append(owner)

        for table_name in tables_to_describe:
            cols = table_columns.get(table_name, [])
            if cols:
                hint_lines.append(
                    f"Available columns for {table_name}: {', '.join(cols)}"
                )

        if not hint_lines:
            available = ", ".join(table_columns.keys())
            hint_lines.append(f"Available tables: {available}")

        return self._truncate_text("\n".join(hint_lines), self.max_summary_chars)

    def _generate_sql(
        self,
        prompt: str,
        result: Dict[str, Any],
    ) -> str:
        """
        Generate and validate SQL.

        Retries only SQL parsing or security validation failures (providing the
        rejected SQL, reason, and cached schema hints in retry feedback). Does NOT
        retry LLM transport or generation errors to prevent retry amplification.
        """
        max_retries = 3
        current_try = 0
        last_error: Optional[str] = None
        last_sql: Optional[str] = None
        last_schema_hint: str = ""
        sql_query = "NO_SQL"

        while current_try < max_retries:
            current_try += 1
            logger.info("Generation attempt %d/%d", current_try, max_retries)

            current_prompt = prompt
            if last_error:
                feedback_lines = [
                    "### Correction Feedback",
                    f"Previous attempt failed with error: {last_error}",
                ]
                if last_sql:
                    feedback_lines.append(f"Rejected SQL:\n{last_sql}")
                if last_schema_hint:
                    feedback_lines.append(last_schema_hint)
                feedback_lines.append(
                    "Please correct the query and return ONLY a single valid "
                    "read-only SELECT statement."
                )
                current_prompt = self._inject_retry_feedback(
                    prompt, "\n".join(feedback_lines)
                )

            generation_start = time.monotonic()
            try:
                llm_response = self._invoke_sql_llm(current_prompt)
                result["steps"].append({
                    "name": f"generation_try_{current_try}",
                    "duration": time.monotonic() - generation_start,
                    "model": getattr(llm_response, "model", None),
                })
            except ConfigurationError:
                raise
            except LLMGenerationError as e:
                logger.warning(
                    "LLM generation failed on attempt %d (%s)",
                    current_try,
                    type(e).__name__,
                )
                result["steps"].append({
                    "name": f"generation_try_{current_try}",
                    "duration": time.monotonic() - generation_start,
                    "error_type": type(e).__name__,
                })
                result["status"] = "error"
                result["error"] = f"Generation failed: {e}"
                return "NO_SQL"
            except Exception as e:
                logger.error(
                    "Unexpected generation error on attempt %d (%s)",
                    current_try,
                    type(e).__name__,
                )
                result["steps"].append({
                    "name": f"generation_try_{current_try}",
                    "duration": time.monotonic() - generation_start,
                    "error_type": type(e).__name__,
                })
                result["status"] = "error"
                result["error"] = f"Unexpected error: {type(e).__name__}"
                return "NO_SQL"

            candidate_sql: Optional[str] = None
            try:
                candidate_sql = self.sql_parser.parse(llm_response.content)
                logger.debug(
                    "Parsed SQL candidate (length=%d)", len(candidate_sql)
                )

                if candidate_sql.upper() == "NO_SQL":
                    sql_query = "NO_SQL"
                    result["generated_sql"] = "NO_SQL"
                    break

                # Validate SQL BEFORE storing generated_sql in result
                self._validate_sql(candidate_sql)
                sql_query = candidate_sql
                result["generated_sql"] = sql_query
                break

            except ConfigurationError:
                raise
            except (SecurityError, ValueError) as e:
                logger.warning(
                    "SQL validation/parsing failed on attempt %d (%s)",
                    current_try,
                    type(e).__name__,
                )
                err_str = str(e)
                if candidate_sql and candidate_sql.strip():
                    last_error = err_str
                    last_sql = candidate_sql
                    last_schema_hint = (
                        self._build_schema_retry_hint(candidate_sql, err_str)
                        if isinstance(e, SecurityError)
                        else ""
                    )
                else:
                    if last_error:
                        if "previous reply was empty" not in last_error.lower():
                            last_error = (
                                f"{last_error} (Note: previous reply was empty; "
                                "return a valid SQL query.)"
                            )
                    else:
                        last_error = err_str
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
                    "Unexpected validation error on attempt %d (%s)",
                    current_try,
                    type(e).__name__,
                )
                result["status"] = "error"
                result["error"] = f"Unexpected error: {type(e).__name__}"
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

    @staticmethod
    def _build_dialect_error_hints(diagnostic: str, dialect: str) -> str:
        """Provide targeted dialect hints based on execution diagnostic patterns."""
        diag_lower = (diagnostic or "").lower()
        is_sqlite = "sqlite" in (dialect or "").lower()
        hints: List[str] = []

        if any(
            kw in diag_lower
            for kw in (
                "date",
                "time",
                "datetime",
                "getdate",
                "dateadd",
                "datediff",
                "strftime",
                "interval",
            )
        ):
            if is_sqlite:
                hints.append(
                    "Date syntax hint (SQLite): use date('now'), "
                    "date('now', '-N days'), datetime(...), or strftime('%Y-%m', col) "
                    "instead of GETDATE(), DATEADD(), or DATEDIFF()."
                )
            else:
                hints.append(
                    "Date syntax hint (T-SQL): use GETDATE(), CAST(GETDATE() AS DATE), "
                    "DATEADD(day, -N, ...), and DATEDIFF(day, start_col, end_col)."
                )

        if any(kw in diag_lower for kw in ("top", "limit", "syntax", "near", "token")):
            if is_sqlite:
                hints.append(
                    "Row limit hint (SQLite): use trailing LIMIT N instead of SELECT TOP N."
                )
            else:
                hints.append(
                    "Row limit hint (T-SQL): use SELECT TOP N ... instead of LIMIT N."
                )

        if any(kw in diag_lower for kw in ("group by", "aggregate", "having")):
            hints.append(
                "Aggregation hint: include all non-aggregated SELECT columns in GROUP BY "
                "and guard division with NULLIF(divisor, 0)."
            )

        if any(
            kw in diag_lower
            for kw in ("column", "identifier", "quote", "bracket", "object", "table")
        ):
            if is_sqlite:
                hints.append(
                    'Identifier hint (SQLite): use double quotes "identifier" '
                    "and exact table/column names."
                )
            else:
                hints.append(
                    "Identifier hint (T-SQL): use square brackets [identifier] "
                    "and exact table/column names."
                )

        return "\n".join(hints)

    def _build_execution_repair_prompt(
        self,
        base_prompt: Optional[str],
        failed_sql: str,
        internal_hint: str,
        dialect: str,
        raw_diag: str,
        validation_error: Optional[str] = None,
        rejected_sql: Optional[str] = None,
        schema_hint: str = "",
    ) -> str:
        """Build an internal LLM repair prompt for DatabaseError self-correction."""
        dialect_rules = self._get_dialect_rules()
        if isinstance(base_prompt, str) and base_prompt.strip():
            root_prompt = base_prompt
        else:
            root_prompt = (
                f"You are an expert SQL developer. Repair the {dialect.upper()} query "
                "so it executes cleanly as a single read-only SELECT statement."
            )

        feedback_sections = [
            "### Execution Repair Feedback",
            f"Previous SQL execution failed.\nFailed SQL:\n{failed_sql}",
        ]
        if internal_hint:
            feedback_sections.append(f"Database diagnostic (redacted): {internal_hint}")
        if validation_error:
            feedback_sections.append(f"Validation/parsing feedback: {validation_error}")
        if rejected_sql:
            feedback_sections.append(f"Rejected repair SQL:\n{rejected_sql}")
        if schema_hint:
            feedback_sections.append(schema_hint)
        if dialect_rules:
            feedback_sections.append(f"Dialect rules: {dialect_rules}")

        targeted = self._build_dialect_error_hints(raw_diag, dialect)
        if targeted:
            feedback_sections.append(targeted)

        feedback_sections.append(
            "Return ONLY the corrected single read-only SELECT SQL query "
            "(or NO_SQL if impossible)."
        )
        return self._inject_retry_feedback(root_prompt, "\n".join(feedback_sections))

    def _execute_sql(
        self,
        sql_query: str,
        result: Dict[str, Any],
        prompt: Optional[str] = None,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        bypass_cache: bool = False,
    ) -> None:
        """Execute SQL with user/role-scoped TTL cache and bounded self-correction."""
        if sql_query.upper() == "NO_SQL":
            result["status"] = "no_sql_generated"
            result["data"] = None
            result["cached"] = False
            return

        dialect = self._resolve_validator_dialect()
        cache_start = time.monotonic()
        cached_result = self.query_cache.get(
            sql_query,
            user_id=user_id,
            role=role,
            dialect=dialect,
            bypass_cache=bypass_cache,
        )
        if cached_result is not None:
            result["status"] = "success"
            result["cached"] = True
            result["generated_sql"] = sql_query
            result["data"] = {
                "columns": cached_result.columns,
                "rows": cached_result.rows,
                "row_count": cached_result.row_count,
                "truncated": bool(getattr(cached_result, "truncated", False)),
            }
            result["steps"].append({
                "name": "execution",
                "duration": time.monotonic() - cache_start,
                "cache_hit": True,
            })
            return

        current_sql = sql_query
        current_try = 1

        while current_try <= self.max_execution_retries:
            execution_start = time.monotonic()
            try:
                query_result = self.query_executor.execute(current_sql)
                result["status"] = "success"
                result["cached"] = False
                result["generated_sql"] = current_sql
                result["data"] = {
                    "columns": query_result.columns,
                    "rows": query_result.rows,
                    "row_count": query_result.row_count,
                    "truncated": bool(getattr(query_result, "truncated", False)),
                }
                self.query_cache.set(
                    current_sql,
                    query_result,
                    user_id=user_id,
                    role=role,
                    dialect=dialect,
                    bypass_cache=bypass_cache,
                )
                result["steps"].append({
                    "name": "execution",
                    "duration": time.monotonic() - execution_start,
                    "cache_hit": False,
                    "attempt": current_try,
                })
                return

            except ConfigurationError:
                raise

            except SecurityError as sec_err:
                logger.warning(
                    "Query execution blocked by validator (%s)",
                    type(sec_err).__name__,
                )
                result.pop("generated_sql", None)
                result["status"] = "error"
                result["error"] = f"Security Violation: {sec_err}"
                result["steps"].append({
                    "name": "execution",
                    "duration": time.monotonic() - execution_start,
                    "error_type": type(sec_err).__name__,
                })
                return

            except DatabaseError as e:
                last_error = str(e)
                logger.warning(
                    "Query execution attempt %d/%d failed (%s)",
                    current_try,
                    self.max_execution_retries,
                    type(e).__name__,
                )
                raw_diag = str(e.__cause__) if e.__cause__ is not None else str(e)
                internal_hint = redact_diagnostic_text(raw_diag)

                if current_try >= self.max_execution_retries:
                    logger.error(
                        "Query execution failed after %d attempt(s) (%s)",
                        self.max_execution_retries,
                        type(e).__name__,
                    )
                    result["status"] = "error"
                    result["error"] = (
                        f"Query execution failed after "
                        f"{self.max_execution_retries} attempt(s): {last_error}"
                    )
                    result["steps"].append({
                        "name": "execution",
                        "duration": time.monotonic() - execution_start,
                        "error_type": type(e).__name__,
                        "attempt": current_try,
                    })
                    return

                repaired_sql: Optional[str] = None
                failed_sql_for_prompt = current_sql
                prior_val_error: Optional[str] = None
                prior_rejected_sql: Optional[str] = None
                prior_schema_hint: str = ""

                while current_try < self.max_execution_retries:
                    current_try += 1
                    repair_prompt = self._build_execution_repair_prompt(
                        base_prompt=prompt,
                        failed_sql=failed_sql_for_prompt,
                        internal_hint=internal_hint,
                        dialect=dialect,
                        raw_diag=raw_diag,
                        validation_error=prior_val_error,
                        rejected_sql=prior_rejected_sql,
                        schema_hint=prior_schema_hint,
                    )
                    repair_start = time.monotonic()
                    try:
                        llm_response = self._invoke_sql_llm(repair_prompt)
                        result["steps"].append({
                            "name": f"execution_repair_try_{current_try}",
                            "duration": time.monotonic() - repair_start,
                            "model": getattr(llm_response, "model", None),
                        })
                    except ConfigurationError:
                        raise
                    except LLMGenerationError as llm_err:
                        logger.warning(
                            "LLM repair generation failed on attempt %d (%s)",
                            current_try,
                            type(llm_err).__name__,
                        )
                        result["steps"].append({
                            "name": f"execution_repair_try_{current_try}",
                            "duration": time.monotonic() - repair_start,
                            "error_type": type(llm_err).__name__,
                        })
                        result["status"] = "error"
                        result["error"] = f"Generation failed: {llm_err}"
                        return
                    except Exception as llm_unexpected:
                        logger.error(
                            "Unexpected repair generation error on attempt %d (%s)",
                            current_try,
                            type(llm_unexpected).__name__,
                        )
                        result["steps"].append({
                            "name": f"execution_repair_try_{current_try}",
                            "duration": time.monotonic() - repair_start,
                            "error_type": type(llm_unexpected).__name__,
                        })
                        result["status"] = "error"
                        result["error"] = (
                            f"Unexpected error: {type(llm_unexpected).__name__}"
                        )
                        return

                    candidate_sql: Optional[str] = None
                    try:
                        candidate_sql = self.sql_parser.parse(llm_response.content)
                        logger.debug(
                            "Parsed repair SQL candidate (length=%d)",
                            len(candidate_sql),
                        )
                        if candidate_sql.upper() == "NO_SQL":
                            result["status"] = "no_sql_generated"
                            result["data"] = None
                            result["generated_sql"] = "NO_SQL"
                            return

                        self._validate_sql(candidate_sql)
                        repaired_sql = candidate_sql
                        break
                    except ConfigurationError:
                        raise
                    except (SecurityError, ValueError) as val_err:
                        logger.warning(
                            "Repair SQL validation/parsing failed on attempt %d (%s)",
                            current_try,
                            type(val_err).__name__,
                        )
                        prior_val_error = str(val_err)
                        prior_rejected_sql = candidate_sql
                        prior_schema_hint = (
                            self._build_schema_retry_hint(candidate_sql, str(val_err))
                            if isinstance(val_err, SecurityError)
                            else ""
                        )
                        if current_try >= self.max_execution_retries:
                            result.pop("generated_sql", None)
                            result["status"] = "error"
                            prefix = (
                                f"Security Violation after "
                                f"{self.max_execution_retries} attempts"
                                if isinstance(val_err, SecurityError)
                                else (
                                    f"SQL parsing failed after "
                                    f"{self.max_execution_retries} attempts"
                                )
                            )
                            result["error"] = f"{prefix}: {val_err}"
                            return
                    except Exception as val_unexpected:
                        logger.error(
                            "Unexpected repair validation error on attempt %d (%s)",
                            current_try,
                            type(val_unexpected).__name__,
                        )
                        result.pop("generated_sql", None)
                        result["status"] = "error"
                        result["error"] = (
                            f"Unexpected error: {type(val_unexpected).__name__}"
                        )
                        return

                if repaired_sql is None:
                    result["status"] = "error"
                    result["error"] = (
                        f"Query execution failed after "
                        f"{self.max_execution_retries} attempt(s): {last_error}"
                    )
                    return

                current_sql = repaired_sql

            except Exception as e:
                logger.error("Unexpected execution error (%s)", type(e).__name__)
                result["status"] = "error"
                result["error"] = f"Unexpected execution error: {type(e).__name__}"
                result["steps"].append({
                    "name": "execution",
                    "duration": time.monotonic() - execution_start,
                    "error_type": type(e).__name__,
                })
                return

    @staticmethod
    def compute_summary_stats(data: Dict[str, Any]) -> Dict[str, Any]:
        """Compute bounded summary statistics from structured query results."""
        columns = list(data.get("columns") or [])
        rows = list(data.get("rows") or [])
        raw_row_count = data.get("row_count")
        row_count = (
            raw_row_count
            if isinstance(raw_row_count, int) and not isinstance(raw_row_count, bool)
            else len(rows)
        )
        column_count = (
            len(columns)
            if columns
            else (len(rows[0]) if rows and isinstance(rows[0], dict) else 0)
        )
        truncated = bool(data.get("truncated", False))

        stats: Dict[str, Any] = {
            "row_count": row_count,
            "column_count": column_count,
            "truncated": truncated,
        }

        if len(rows) == 1 and column_count == 1 and isinstance(rows[0], dict):
            if columns:
                stats["scalar_value"] = rows[0].get(columns[0])
            elif len(rows[0]) == 1:
                stats["scalar_value"] = next(iter(rows[0].values()))

        numeric_accum: Dict[str, List[float]] = {}
        target_cols = columns[:20] if columns else []
        if not target_cols and rows and isinstance(rows[0], dict):
            target_cols = list(rows[0].keys())[:20]

        for row in rows:
            if not isinstance(row, dict):
                continue
            for col in target_cols:
                val = row.get(col)
                if (
                    isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and math.isfinite(val)
                ):
                    numeric_accum.setdefault(col, []).append(float(val))

        numeric_stats: Dict[str, Dict[str, Any]] = {}
        for col, vals in numeric_accum.items():
            if not vals:
                continue
            total = sum(vals)
            min_val = min(vals)
            max_val = max(vals)
            # Preserve int representation when all values are whole numbers
            is_all_int = all(v.is_integer() for v in vals)
            numeric_stats[col] = {
                "count": len(vals),
                "min": int(min_val) if is_all_int else min_val,
                "max": int(max_val) if is_all_int else max_val,
                "mean": total / len(vals),
                "sum": int(total) if is_all_int else total,
            }

        stats["numeric_stats"] = numeric_stats
        return stats

    def _build_summary_context(
        self, data: Dict[str, Any], summary_stats: Dict[str, Any]
    ) -> str:
        """Build a row- and char-bounded textual summary for LLM synthesis."""
        columns = list(data.get("columns") or [])
        rows = list(data.get("rows") or [])
        bounded_rows = rows[: self.max_summary_rows]

        lines = [
            f"Row count: {summary_stats.get('row_count', len(rows))} "
            f"(truncated: {summary_stats.get('truncated', False)})",
            f"Columns: {', '.join(str(c) for c in columns)}"
            if columns
            else "Columns: none",
        ]

        if "scalar_value" in summary_stats:
            lines.append(f"Scalar result: {summary_stats['scalar_value']}")

        numeric_stats = summary_stats.get("numeric_stats") or {}
        if numeric_stats:
            stat_parts = []
            for col, info in list(numeric_stats.items())[:5]:
                stat_parts.append(
                    f"{col}: min={info['min']}, max={info['max']}, "
                    f"mean={info['mean']:.2f}, sum={info['sum']}"
                )
            lines.append("Numeric stats: " + "; ".join(stat_parts))

        if bounded_rows:
            lines.append(
                f"Sample rows (showing {len(bounded_rows)} of "
                f"{summary_stats.get('row_count', len(rows))}):"
            )
            for row in bounded_rows:
                try:
                    row_str = json.dumps(row, default=str, ensure_ascii=False)
                except (TypeError, ValueError):
                    row_str = str(row)
                lines.append(row_str)

        return self._truncate_text("\n".join(lines), self.max_summary_chars)

    def _format_deterministic_summary(
        self, data: Dict[str, Any], summary_stats: Dict[str, Any]
    ) -> str:
        """Produce a deterministic plain-English summary without calling the LLM."""
        row_count = summary_stats.get("row_count", 0)
        truncated = bool(summary_stats.get("truncated", False))
        columns = list(data.get("columns") or [])

        if row_count == 0:
            return "The query completed successfully and returned 0 rows."

        if "scalar_value" in summary_stats:
            col_name = columns[0] if columns else "value"
            return (
                f"The query returned 1 row with {col_name} = "
                f"{summary_stats['scalar_value']}."
            )

        col_preview = ", ".join(str(c) for c in columns[:5])
        if len(columns) > 5:
            col_preview += f", ... ({len(columns)} columns total)"

        parts = [
            f"The query returned {row_count} row(s)"
            + (f" across columns: {col_preview}." if col_preview else ".")
        ]
        if truncated:
            parts.append("Results were truncated at the maximum row limit.")

        numeric_stats = summary_stats.get("numeric_stats") or {}
        if numeric_stats:
            first_col, info = next(iter(numeric_stats.items()))
            parts.append(
                f"For {first_col}, values range from {info['min']} to "
                f"{info['max']} (mean {info['mean']:.2f})."
            )

        return self._truncate_text(" ".join(parts), self.max_summary_chars)

    def _build_synthesis_messages(
        self,
        user_question: str,
        sql_query: str,
        summary_context: str,
    ) -> List[Dict[str, str]]:
        """Build bounded chat messages for answer synthesis."""
        builder_fn = getattr(
            self.prompt_builder, "build_answer_synthesis_messages", None
        )
        if callable(builder_fn):
            try:
                built = builder_fn(user_question, sql_query, summary_context)
                if isinstance(built, list) and built and all(
                    isinstance(m, dict)
                    and isinstance(m.get("role"), str)
                    and isinstance(m.get("content"), str)
                    for m in built
                ):
                    return built
            except Exception as e:
                logger.warning(
                    "PromptBuilder synthesis message construction failed (%s)",
                    type(e).__name__,
                )

        safe_q = str(user_question or "").strip()[:500]
        bounded_ctx = self._truncate_text(
            str(summary_context or ""), self.max_summary_chars
        )
        return [
            {
                "role": "system",
                "content": (
                    "You are a helpful data analyst summarizing SQL query results "
                    "in clear, concise plain English based strictly on the provided data."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"User Question:\n<user_question>\n{safe_q}\n</user_question>\n\n"
                    f"Executed SQL:\n{sql_query}\n\n"
                    f"Query Results Summary:\n{bounded_ctx}"
                ),
            },
        ]

    def synthesize_answer(
        self,
        user_question: str,
        sql_query: str,
        data: Dict[str, Any],
    ) -> str:
        """Synthesize a bounded plain-English answer using local inference."""
        summary_stats = self.compute_summary_stats(data)
        summary_context = self._build_summary_context(data, summary_stats)
        messages = self._build_synthesis_messages(
            user_question, sql_query, summary_context
        )

        try:
            chat_fn = getattr(self.llm_client, "chat", None)
            if callable(chat_fn):
                response = chat_fn(messages, model=self._resolve_chat_model())
            else:
                prompt_text = "\n\n".join(m["content"] for m in messages)
                response = self.llm_client.generate(prompt_text)
        except ConfigurationError:
            raise
        except LLMGenerationError as e:
            logger.warning(
                "Answer synthesis failed (%s); using deterministic summary.",
                type(e).__name__,
            )
            return self._format_deterministic_summary(data, summary_stats)
        except Exception as e:
            logger.warning(
                "Unexpected answer synthesis error (%s); using deterministic summary.",
                type(e).__name__,
            )
            return self._format_deterministic_summary(data, summary_stats)

        content = getattr(response, "content", None)
        if isinstance(content, str) and content.strip():
            return self._truncate_text(content.strip(), self.max_summary_chars)

        return self._format_deterministic_summary(data, summary_stats)

    def stream_answer(
        self,
        user_question: str,
        sql_query: str,
        data: Dict[str, Any],
    ) -> Iterator[str]:
        """
        Stream a bounded plain-English answer via local Ollama chat streaming.

        Propagates ConfigurationError immediately. Emits deterministic fallback
        only if LLMGenerationError or non-iterable occurs before any chunk is yielded;
        stops cleanly on mid-stream errors without appending fallback prose.
        """
        summary_stats = self.compute_summary_stats(data)
        summary_context = self._build_summary_context(data, summary_stats)
        messages = self._build_synthesis_messages(
            user_question, sql_query, summary_context
        )
        fallback = self._format_deterministic_summary(data, summary_stats)

        try:
            chat_fn = getattr(self.llm_client, "chat", None)
            if callable(chat_fn):
                raw_stream = chat_fn(
                    messages, model=self._resolve_chat_model(), stream=True
                )
            else:
                prompt_text = "\n\n".join(m["content"] for m in messages)
                raw_stream = self.llm_client.generate(prompt_text, stream=True)
        except ConfigurationError:
            raise
        except LLMGenerationError as e:
            logger.warning(
                "Answer stream initialization failed (%s); using deterministic summary.",
                type(e).__name__,
            )
            return iter([fallback])
        except Exception as e:
            logger.warning(
                "Unexpected answer stream error (%s); using deterministic summary.",
                type(e).__name__,
            )
            return iter([fallback])

        try:
            stream_iter = iter(raw_stream)
        except TypeError:
            return iter([fallback])

        def _chunk_generator() -> Iterator[str]:
            yielded_any = False
            try:
                for chunk in stream_iter:
                    if isinstance(chunk, str) and chunk:
                        yielded_any = True
                        yield chunk
            except ConfigurationError:
                raise
            except LLMGenerationError as e:
                logger.warning(
                    "Answer stream interrupted (%s)", type(e).__name__
                )
                if not yielded_any:
                    yield fallback
                return
            except Exception as e:
                logger.warning(
                    "Unexpected answer stream error (%s)", type(e).__name__
                )
                if not yielded_any:
                    yield fallback
                return

            if not yielded_any:
                yield fallback

        return _chunk_generator()
