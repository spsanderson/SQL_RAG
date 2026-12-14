"""
SQL Validator Module.

Validates SQL queries using dialect-aware AST parsing (sqlglot) to prevent
SQL injection, unauthorized writes/admin commands, schema violations,
excessive complexity, and unbounded result sets.
"""
import json
from typing import Any, Dict, List, Optional, Set, Tuple, Type

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

from ..core.exceptions import SecurityError
from ..database.models import SchemaElement


# Allowed top-level read-only query AST node types
_ALLOWED_ROOT_TYPES: Tuple[Type[exp.Expr], ...] = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
)

# Forbidden AST node types anywhere in the query tree
_FORBIDDEN_EXPRESSIONS: Tuple[Type[exp.Expr], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.TruncateTable,
    exp.Grant,
    exp.Revoke,
    exp.Pragma,
    exp.Attach,
    exp.Detach,
    exp.Commit,
    exp.Rollback,
    exp.Transaction,
    exp.Set,
    exp.Execute,
    exp.Declare,
    exp.Into,
    exp.Copy,
    exp.LoadData,
    exp.Kill,
    exp.Use,
    exp.Lock,
    exp.Analyze,
    exp.Refresh,
    exp.Show,
    exp.Describe,
    exp.Command,
)

# Dangerous functions, table-valued functions, and stored procedures
_FORBIDDEN_FUNCTIONS: Set[str] = {
    "OPENROWSET",
    "OPENDATASOURCE",
    "OPENQUERY",
    "OPENXML",
    "BULK",
    "LOAD_EXTENSION",
    "FTS3_TOKENIZER",
    "WRITEFILE",
    "READFILE",
    "EDIT",
    "EXEC",
    "EXECUTE",
    "WAITFOR",
    "DBCC",
    "SHUTDOWN",
    "BACKUP",
    "RESTORE",
    "PG_SLEEP",
    "SLEEP",
    "BENCHMARK",
    "FN_DIRTREE",
    "FN_MY_PERMISSIONS",
    "HAS_DBACCESS",
    "IS_SRVROLEMEMBER",
    "SUSER_SNAME",
}

_FORBIDDEN_FUNCTION_PREFIXES: Tuple[str, ...] = (
    "XP_",
    "SP_",
    "SYS.XP_",
    "SYS.SP_",
)

# Default schemas that can match unqualified table names in the allowlist
_DEFAULT_SCHEMAS: Set[str] = {"DBO", "MAIN"}

_DIALECT_ALIASES: Dict[str, str] = {
    "tsql": "tsql",
    "t-sql": "tsql",
    "sqlserver": "tsql",
    "mssql": "tsql",
    "sqlite": "sqlite",
}


class SQLValidator:
    """
    Validates SQL queries using AST-based allowlist analysis.

    Enforces:
    - Single read-only SELECT / set-operation statement (no DML/DDL/admin/stacked)
    - Table & view allowlist validation (CTE-aware, schema-qualified, quoted)
    - Alias-aware column validation (ignoring string literals)
    - Complexity limits (JOINs including comma-joins, subqueries, no recursive CTEs)
    - Bounded top-level result limits (TOP / LIMIT / FETCH <= max_rows)
    """

    DEFAULT_MAX_QUERY_LENGTH: int = 10000

    def __init__(
        self,
        schema_elements: Optional[List[SchemaElement]] = None,
        schema_json_path: Optional[str] = None,
        dialect: str = "tsql",
        max_rows: int = 10000,
        max_joins: int = 5,
        max_subqueries: int = 3,
        require_schema: bool = False,
    ):
        """
        Initialize the SQL validator.

        Args:
            schema_elements: Optional list of SchemaElement objects.
            schema_json_path: Optional path to a JSON schema file.
            dialect: SQL dialect ('tsql', 'sqlserver', 'mssql', 'sqlite').
            max_rows: Maximum allowed TOP/LIMIT value.
            max_joins: Maximum allowed JOIN count (including comma-joins).
            max_subqueries: Maximum allowed SELECT blocks in a query.
            require_schema: If True, fail closed when table allowlist is empty.
        """
        if max_rows <= 0:
            raise ValueError("max_rows must be a positive integer.")
        if max_joins < 0:
            raise ValueError("max_joins must be non-negative.")
        if max_subqueries <= 0:
            raise ValueError("max_subqueries must be a positive integer.")

        self.schema = schema_elements
        self.dialect = self._normalize_dialect(dialect)
        self.max_rows = max_rows
        self.max_joins = max_joins
        self.max_subqueries = max_subqueries
        self.require_schema = require_schema
        self.max_query_length = self.DEFAULT_MAX_QUERY_LENGTH

        self._table_names: Set[str] = set()
        self._column_map: Dict[str, Set[str]] = {}
        self._schema_provided: bool = (
            schema_elements is not None or schema_json_path is not None
        )

        if schema_elements is not None:
            self._load_from_schema_elements(schema_elements)
        elif schema_json_path is not None:
            self._load_from_json(schema_json_path)

    @staticmethod
    def _normalize_dialect(dialect: str) -> str:
        """Normalize user-facing dialect names to sqlglot dialect identifiers."""
        key = dialect.strip().lower()
        return _DIALECT_ALIASES.get(key, key)

    def _load_from_schema_elements(
        self, schema: List[SchemaElement]
    ) -> None:
        """Load table, view, and column allowlists from SchemaElement list."""
        for element in schema:
            elem_type = (element.type or "").strip().lower()
            if elem_type in ("table", "view"):
                table_key = element.name.strip().upper()
                if table_key:
                    self._table_names.add(table_key)
                    self._column_map.setdefault(table_key, set())
            elif elem_type == "column" and element.metadata:
                table_name = str(
                    element.metadata.get("table", "")
                ).strip().upper()
                if table_name:
                    col_set = self._column_map.setdefault(table_name, set())
                    col_name = element.name.split(".")[-1].strip().upper()
                    if col_name:
                        col_set.add(col_name)

    def _load_from_json(self, schema_json_path: str) -> None:
        """
        Load schema information from a JSON file.

        Expected format:
        {
            "TableName": {
                "columns": [
                    {"name": "column_name", "type": "type", ...},
                    ...
                ],
                "foreign_keys": [...]
            },
            ...
        }

        Raises:
            SecurityError: If the schema file cannot be loaded or is malformed.
        """
        try:
            with open(schema_json_path, "r", encoding="utf-8") as f:
                schema_data: Any = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise SecurityError(f"Failed to load schema file: {e}") from e

        if not isinstance(schema_data, dict):
            raise SecurityError(
                "Invalid schema JSON format: expected top-level object "
                "mapping table names to metadata."
            )

        for table_name, table_info in schema_data.items():
            if not isinstance(table_name, str) or not table_name.strip():
                raise SecurityError(
                    "Invalid schema JSON format: table name must be a "
                    "non-empty string."
                )
            if not isinstance(table_info, dict):
                raise SecurityError(
                    f"Invalid schema JSON format for table '{table_name}': "
                    "expected object."
                )

            upper_table = table_name.strip().upper()
            self._table_names.add(upper_table)
            col_set = self._column_map.setdefault(upper_table, set())

            if "columns" in table_info:
                columns = table_info["columns"]
                if not isinstance(columns, list):
                    raise SecurityError(
                        f"Invalid schema JSON format for table '{table_name}': "
                        "'columns' must be a list."
                    )
                for column in columns:
                    if not isinstance(column, dict) or not isinstance(
                        column.get("name"), str
                    ):
                        raise SecurityError(
                            f"Invalid column entry in table '{table_name}': "
                            "expected object with string 'name'."
                        )
                    col_name = column["name"].strip().upper()
                    if col_name:
                        col_set.add(col_name)

    @property
    def table_names(self) -> Set[str]:
        """Get the set of valid table and view names."""
        return self._table_names

    @property
    def column_map(self) -> Dict[str, Set[str]]:
        """Get the mapping of table names to column names."""
        return self._column_map

    def _parse_query(self, query: str) -> exp.Expr:
        """
        Tokenize and parse a single SQL statement into a sqlglot AST.

        Rejects empty queries, overly long queries, stacked batches,
        and syntax errors.
        """
        if not isinstance(query, str) or not query.strip():
            raise SecurityError("Query cannot be empty.")

        if len(query) > self.max_query_length:
            raise SecurityError(
                f"Query exceeds maximum length ({self.max_query_length} chars)."
            )

        try:
            tokens = sqlglot.tokenize(query, read=self.dialect)
        except SqlglotError as e:
            raise SecurityError(f"Failed to tokenize SQL query: {e}") from e

        if not tokens:
            raise SecurityError("Query cannot be empty.")

        # Reject stacked statements (any semicolon except a single trailing one)
        for idx, token in enumerate(tokens):
            if token.token_type == TokenType.SEMICOLON and idx != len(tokens) - 1:
                raise SecurityError(
                    "Multiple SQL statements / stacked queries are not allowed."
                )

        try:
            statements = sqlglot.parse(query, read=self.dialect)
        except SqlglotError as e:
            raise SecurityError(f"Failed to parse SQL query: {e}") from e

        non_empty = [stmt for stmt in statements if stmt is not None]
        if len(non_empty) != 1:
            raise SecurityError("Only a single SQL statement is allowed.")

        return non_empty[0]

    def validate(self, query: str) -> bool:
        """
        Run all security, schema, column, complexity, and result-limit checks.

        Args:
            query: The SQL query string to validate.

        Returns:
            True if all validation checks pass.

        Raises:
            SecurityError: If any validation check fails.
        """
        stmt = self._parse_query(query)
        self._validate_query_ast(stmt)
        self._validate_schema_ast(stmt)
        self._validate_columns_ast(stmt)
        self._validate_complexity_ast(stmt)
        self._enforce_result_limit_ast(stmt)
        return True

    def validate_query(self, query: str) -> bool:
        """
        Validate that a SQL query is a single read-only SELECT statement
        with no prohibited operations, INTO clauses, or dangerous functions.

        Args:
            query: The SQL query string to validate.

        Returns:
            True if valid.

        Raises:
            SecurityError: If the query violates read-only allowlist rules.
        """
        stmt = self._parse_query(query)
        return self._validate_query_ast(stmt)

    def _validate_query_ast(self, stmt: exp.Expr) -> bool:
        """AST-level read-only statement allowlist check."""
        if not isinstance(stmt, _ALLOWED_ROOT_TYPES):
            raise SecurityError(
                f"Only read-only SELECT queries are allowed; "
                f"got '{type(stmt).__name__}'."
            )

        for node in stmt.walk():
            if isinstance(node, _FORBIDDEN_EXPRESSIONS):
                raise SecurityError(
                    f"Prohibited SQL operation detected: {type(node).__name__}"
                )

            if isinstance(node, exp.Select) and node.args.get("into") is not None:
                raise SecurityError("SELECT INTO statements are not allowed.")

            if isinstance(node, exp.Anonymous):
                self._check_forbidden_function_name(node.name)
            elif isinstance(node, exp.Func):
                self._check_forbidden_function_name(node.sql_name())

            if isinstance(node, exp.Table):
                if isinstance(node.this, (exp.Anonymous, exp.Func)):
                    name = (
                        node.this.name
                        if isinstance(node.this, exp.Anonymous)
                        else node.this.sql_name()
                    )
                    self._check_forbidden_function_name(name)
                    raise SecurityError(
                        f"Table-valued function '{name}' is not allowed."
                    )

        return True

    @staticmethod
    def _check_forbidden_function_name(name: str) -> None:
        """Reject dangerous SQL functions, external accessors, and procs."""
        upper = (name or "").strip().upper()
        if not upper:
            return
        if upper in _FORBIDDEN_FUNCTIONS or any(
            upper.startswith(prefix) for prefix in _FORBIDDEN_FUNCTION_PREFIXES
        ):
            raise SecurityError(
                f"Query references prohibited function or procedure: {upper}"
            )

    def validate_schema(self, query: str) -> bool:
        """
        Validate that all referenced tables/views exist in the schema allowlist.

        Handles CTE aliases, schema-qualified names (e.g., ``dbo.Patients``),
        quoted/bracketed identifiers, comma-joins, and subqueries. Fails
        closed if ``require_schema`` is True or an explicit empty schema was
        provided.

        Args:
            query: The SQL query.

        Returns:
            True if valid.

        Raises:
            SecurityError: If an invalid table is referenced or allowlist is empty.
        """
        stmt = self._parse_query(query)
        return self._validate_schema_ast(stmt)

    def _validate_schema_ast(self, stmt: exp.Expr) -> bool:
        """AST-level table/view allowlist validation."""
        if not self._table_names:
            if self.require_schema or self._schema_provided:
                raise SecurityError(
                    "Schema allowlist is empty; cannot validate table references."
                )
            return True

        cte_names: Set[str] = {
            cte.alias_or_name.upper()
            for cte in stmt.find_all(exp.CTE)
            if cte.alias_or_name
        }

        for table in stmt.find_all(exp.Table):
            table_name = (table.name or "").strip().upper()
            db_name = (table.db or "").strip().upper()
            catalog_name = (table.catalog or "").strip().upper()

            if not table_name:
                raise SecurityError("Invalid or dynamic table reference detected.")

            if catalog_name:
                full_name = f"{catalog_name}.{db_name}.{table_name}"
                if full_name not in self._table_names:
                    raise SecurityError(
                        f"Query references invalid cross-database table: {full_name}"
                    )
                continue

            if not db_name and table_name in cte_names:
                continue

            if db_name:
                qualified = f"{db_name}.{table_name}"
                if qualified in self._table_names:
                    continue
                if db_name in _DEFAULT_SCHEMAS and table_name in self._table_names:
                    continue
                raise SecurityError(
                    f"Query references invalid table: {db_name}.{table_name}"
                )

            if table_name not in self._table_names:
                raise SecurityError(
                    f"Query references invalid table: {table_name}"
                )

        return True

    def validate_columns(self, query: str) -> bool:
        """
        Validate that referenced columns exist in their respective tables.

        Uses AST scope resolution so table aliases (e.g., ``Patients AS p``)
        are resolved to real tables, CTEs/subqueries do not cause false
        positives, and string literals (e.g., ``'Patients.csv'``) are ignored.

        Args:
            query: The SQL query.

        Returns:
            True if valid.

        Raises:
            SecurityError: If an invalid column reference is detected.
        """
        stmt = self._parse_query(query)
        return self._validate_columns_ast(stmt)

    def _validate_columns_ast(self, stmt: exp.Expr) -> bool:
        """AST-level scope- and alias-aware column validation."""
        if not self._column_map:
            return True

        cte_names: Set[str] = {
            cte.alias_or_name.upper()
            for cte in stmt.find_all(exp.CTE)
            if cte.alias_or_name
        }
        self._validate_node_columns(stmt, {}, cte_names)
        return True

    def _resolve_table_key(self, table: exp.Table) -> Optional[str]:
        """Resolve an AST Table node to a key in ``self._column_map``."""
        table_name = (table.name or "").strip().upper()
        db_name = (table.db or "").strip().upper()
        if not table_name:
            return None
        if db_name:
            qualified = f"{db_name}.{table_name}"
            if qualified in self._column_map:
                return qualified
            if db_name in _DEFAULT_SCHEMAS and table_name in self._column_map:
                return table_name
            return None
        return table_name if table_name in self._column_map else None

    def _validate_node_columns(
        self,
        node: exp.Expr,
        outer_scope: Dict[str, Optional[str]],
        cte_names: Set[str],
    ) -> None:
        """Recursively validate column references within query scopes."""
        # Handle WITH clauses attached to Select/Union/Intersect/Except
        with_node = node.args.get("with_")
        if isinstance(with_node, exp.With):
            for cte in with_node.expressions:
                if isinstance(cte, exp.CTE) and cte.this is not None:
                    self._validate_node_columns(cte.this, {}, cte_names)

        if isinstance(node, (exp.Union, exp.Intersect, exp.Except)):
            if node.this is not None:
                self._validate_node_columns(node.this, outer_scope, cte_names)
            if node.expression is not None:
                self._validate_node_columns(
                    node.expression, outer_scope, cte_names
                )
            return

        if not isinstance(node, exp.Select):
            return

        local_scope: Dict[str, Optional[str]] = dict(outer_scope)
        direct_real_tables: List[str] = []
        has_opaque_source = False

        sources: List[exp.Expr] = []
        from_clause = node.args.get("from_")
        if isinstance(from_clause, exp.From) and from_clause.this is not None:
            sources.append(from_clause.this)
        for join in node.args.get("joins") or []:
            if isinstance(join, exp.Join) and join.this is not None:
                sources.append(join.this)

        for source in sources:
            if isinstance(source, exp.Table):
                tname = (source.name or "").strip().upper()
                alias = (source.alias or "").strip().upper()
                if not source.db and tname in cte_names:
                    local_scope[alias or tname] = None
                    has_opaque_source = True
                else:
                    resolved = self._resolve_table_key(source)
                    if resolved is None or not self._column_map.get(resolved):
                        has_opaque_source = True
                    else:
                        direct_real_tables.append(resolved)
                    if alias:
                        local_scope[alias] = resolved
                    else:
                        local_scope[tname] = resolved
            elif isinstance(source, exp.Subquery):
                alias = (source.alias or "").strip().upper()
                if alias:
                    local_scope[alias] = None
                has_opaque_source = True
                if source.this is not None:
                    self._validate_node_columns(
                        source.this, outer_scope, cte_names
                    )
            else:
                has_opaque_source = True

        # Projection aliases valid in ORDER BY / GROUP BY / HAVING
        proj_aliases: Set[str] = {
            expr.alias.strip().upper()
            for expr in node.expressions
            if isinstance(expr, exp.Alias) and expr.alias
        }

        all_direct_cols: Set[str] = set()
        if not has_opaque_source and direct_real_tables:
            for tbl_key in direct_real_tables:
                all_direct_cols.update(self._column_map.get(tbl_key, set()))

        outer_cols: Set[str] = set()
        outer_has_opaque = False
        for outer_tbl_key in outer_scope.values():
            if outer_tbl_key is None or not self._column_map.get(outer_tbl_key):
                outer_has_opaque = True
            else:
                outer_cols.update(self._column_map[outer_tbl_key])

        # Inspect direct columns & recurse into nested subqueries
        self._walk_select_expressions(
            node,
            local_scope=local_scope,
            direct_real_tables=direct_real_tables,
            has_opaque_source=has_opaque_source,
            all_direct_cols=all_direct_cols,
            outer_cols=outer_cols,
            outer_has_opaque=outer_has_opaque,
            proj_aliases=proj_aliases,
            cte_names=cte_names,
        )

    def _walk_select_expressions(
        self,
        select_node: exp.Select,
        local_scope: Dict[str, Optional[str]],
        direct_real_tables: List[str],
        has_opaque_source: bool,
        all_direct_cols: Set[str],
        outer_cols: Set[str],
        outer_has_opaque: bool,
        proj_aliases: Set[str],
        cte_names: Set[str],
    ) -> None:
        """Walk expressions owned directly by ``select_node``."""
        stack: List[exp.Expr] = []
        for key, value in select_node.args.items():
            if key in ("with_", "from_"):
                continue
            if key == "joins":
                # Validate ON / USING predicates on joins, not join.this (already handled)
                for join in value or []:
                    if isinstance(join, exp.Join):
                        for j_key, j_val in join.args.items():
                            if j_key == "this":
                                continue
                            if isinstance(j_val, exp.Expr):
                                stack.append(j_val)
                            elif isinstance(j_val, list):
                                stack.extend(
                                    v for v in j_val if isinstance(v, exp.Expr)
                                )
                continue
            if isinstance(value, exp.Expr):
                stack.append(value)
            elif isinstance(value, list):
                stack.extend(v for v in value if isinstance(v, exp.Expr))

        while stack:
            current = stack.pop()
            if isinstance(current, exp.Subquery):
                if current.this is not None:
                    self._validate_node_columns(
                        current.this, local_scope, cte_names
                    )
                continue
            if isinstance(current, _ALLOWED_ROOT_TYPES):
                self._validate_node_columns(current, local_scope, cte_names)
                continue

            if isinstance(current, exp.Column):
                col_name = (current.name or "").strip().upper()
                if col_name and col_name != "*":
                    if current.table:
                        qualifier = current.table.strip().upper()
                        if qualifier in local_scope:
                            resolved_table = local_scope[qualifier]
                            if resolved_table is not None:
                                valid_cols = self._column_map.get(
                                    resolved_table, set()
                                )
                                if valid_cols and col_name not in valid_cols:
                                    raise SecurityError(
                                        f"Query references invalid column: "
                                        f"{current.table}.{current.name}"
                                    )
                        elif (
                            qualifier in self._column_map
                            and self._column_map[qualifier]
                        ):
                            if col_name not in self._column_map[qualifier]:
                                raise SecurityError(
                                    f"Query references invalid column: "
                                    f"{current.table}.{current.name}"
                                )
                    elif (
                        not has_opaque_source
                        and direct_real_tables
                        and not outer_has_opaque
                    ):
                        if (
                            col_name not in all_direct_cols
                            and col_name not in proj_aliases
                            and col_name not in outer_cols
                        ):
                            raise SecurityError(
                                f"Query references invalid column: {current.name}"
                            )
                continue

            for child in current.iter_expressions():
                stack.append(child)

    def validate_complexity(self, query: str) -> bool:
        """
        Validate query complexity via AST.

        Rejects recursive CTEs (both explicit ``WITH RECURSIVE`` and implicit
        T-SQL self/mutually-recursive CTEs), excessive JOINs (explicit and
        implicit comma-joins), and excessive nested SELECT statements.

        Args:
            query: The SQL query.

        Returns:
            True if valid.

        Raises:
            SecurityError: If query exceeds complexity thresholds.
        """
        stmt = self._parse_query(query)
        return self._validate_complexity_ast(stmt)

    def _validate_complexity_ast(self, stmt: exp.Expr) -> bool:
        """AST-level complexity and recursion checks."""
        # Reject recursive CTEs (explicit WITH RECURSIVE or self/cyclic reference)
        for with_node in stmt.find_all(exp.With):
            if with_node.args.get("recursive"):
                raise SecurityError("Recursive CTEs are not allowed.")

            cte_list = [
                cte for cte in with_node.expressions if isinstance(cte, exp.CTE)
            ]
            cte_names = [
                (cte.alias_or_name or "").strip().upper() for cte in cte_list
            ]
            for idx, cte in enumerate(cte_list):
                self_or_forward = {n for n in cte_names[idx:] if n}
                if cte.this is not None:
                    for table in cte.this.find_all(exp.Table):
                        if (
                            not table.db
                            and (table.name or "").strip().upper()
                            in self_or_forward
                        ):
                            raise SecurityError(
                                "Recursive CTEs are not allowed."
                            )

        # Count all JOINs (sqlglot parses comma-joins as Join nodes too)
        join_count = sum(1 for _ in stmt.find_all(exp.Join))
        if join_count > self.max_joins:
            raise SecurityError(
                f"Query too complex: {join_count} JOINs (max {self.max_joins})"
            )

        # Count total SELECT blocks (outer + subqueries + CTEs + UNION branches)
        select_count = sum(1 for _ in stmt.find_all(exp.Select))
        if select_count > self.max_subqueries:
            raise SecurityError(
                f"Query too complex: {select_count} SELECT statements "
                f"(max {self.max_subqueries})"
            )

        return True

    def enforce_result_limit(self, query: str) -> bool:
        """
        Enforce that the top-level query has a bounded numeric result limit
        (``TOP N``, ``LIMIT N``, or ``FETCH NEXT N ROWS`` with ``1 <= N <= max_rows``)
        or is a guaranteed single-row scalar aggregate query.

        Args:
            query: The SQL query.

        Returns:
            True if valid.

        Raises:
            SecurityError: If no valid top-level result limit is present.
        """
        stmt = self._parse_query(query)
        return self._enforce_result_limit_ast(stmt)

    def _enforce_result_limit_ast(self, stmt: exp.Expr) -> bool:
        """AST-level top-level result limit verification."""
        limit_node = stmt.args.get("limit")
        if limit_node is not None:
            limit_options = limit_node.args.get("limit_options")
            if limit_options is not None and limit_options.args.get("percent"):
                raise SecurityError(
                    "Percentage-based TOP/LIMIT clauses are not allowed."
                )

            limit_expr: Optional[exp.Expr] = None
            if isinstance(limit_node, exp.Limit):
                limit_expr = limit_node.expression
            elif isinstance(limit_node, exp.Fetch):
                limit_expr = limit_node.args.get("count")

            while isinstance(limit_expr, exp.Paren):
                limit_expr = limit_expr.this

            if (
                not isinstance(limit_expr, exp.Literal)
                or limit_expr.is_string
            ):
                raise SecurityError(
                    "Result limit must be a positive integer literal."
                )

            try:
                limit_value = int(limit_expr.this)
            except (TypeError, ValueError) as e:
                raise SecurityError(
                    "Result limit must be a positive integer literal."
                ) from e

            if limit_value <= 0:
                raise SecurityError(
                    "Result limit must be greater than zero."
                )
            if limit_value > self.max_rows:
                raise SecurityError(
                    f"Result limit {limit_value} exceeds maximum allowed "
                    f"({self.max_rows})."
                )
            return True

        if self._is_scalar_aggregate_only(stmt):
            return True

        raise SecurityError(
            f"Query must include a top-level numeric result limit "
            f"(TOP or LIMIT <= {self.max_rows}) or be a scalar aggregation."
        )

    @classmethod
    def _is_scalar_aggregate_only(cls, stmt: exp.Expr) -> bool:
        """
        Return True iff ``stmt`` is a SELECT guaranteed to return at most 1 row
        (no GROUP BY, no window functions, every projection is an aggregate).
        """
        if not isinstance(stmt, exp.Select):
            return False
        if stmt.args.get("group") is not None:
            return False
        if not stmt.expressions:
            return False

        for projection in stmt.expressions:
            expr = (
                projection.this
                if isinstance(projection, exp.Alias)
                else projection
            )
            if expr is None:
                return False
            # Window functions (e.g. COUNT(*) OVER()) fan out across all rows
            if next(expr.find_all(exp.Window), None) is not None:
                return False
            # Must contain at least one aggregate function
            if next(expr.find_all(exp.AggFunc), None) is None:
                return False
            # Must not reference bare columns or * outside aggregate functions
            if cls._has_unaggregated_column_or_star(expr):
                return False

        return True

    @classmethod
    def _has_unaggregated_column_or_star(cls, node: exp.Expr) -> bool:
        """Return True if ``node`` has any Column or Star outside AggFunc."""
        if isinstance(node, exp.AggFunc):
            return False
        if isinstance(node, (exp.Column, exp.Star)):
            return True
        return any(
            cls._has_unaggregated_column_or_star(child)
            for child in node.iter_expressions()
        )
