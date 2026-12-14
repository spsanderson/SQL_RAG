"""
Tests for SQLValidator.

Tests cover AST-based read-only allowlist enforcement, SQL injection bypass
prevention, schema/CTE/view validation, alias-aware column validation,
complexity & recursion checks, top-level result limit enforcement,
unified validate(), and JSON schema loading.
"""
import json
import os
import tempfile

import pytest

from src.core.exceptions import SecurityError
from src.database.models import SchemaElement
from src.validation.validator import SQLValidator


@pytest.fixture
def sample_schema():
    """Return a realistic healthcare schema with tables, views, and columns."""
    return [
        SchemaElement(name="Patients", type="table"),
        SchemaElement(
            name="Patients.id",
            type="column",
            metadata={"table": "Patients", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Patients.name",
            type="column",
            metadata={"table": "Patients", "dtype": "TEXT"},
        ),
        SchemaElement(
            name="Patients.status",
            type="column",
            metadata={"table": "Patients", "dtype": "TEXT"},
        ),
        SchemaElement(name="Visits", type="table"),
        SchemaElement(
            name="Visits.id",
            type="column",
            metadata={"table": "Visits", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Visits.patient_id",
            type="column",
            metadata={"table": "Visits", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Visits.visit_date",
            type="column",
            metadata={"table": "Visits", "dtype": "DATE"},
        ),
        SchemaElement(name="ActivePatients", type="view"),
        SchemaElement(
            name="ActivePatients.id",
            type="column",
            metadata={"table": "ActivePatients", "dtype": "INTEGER"},
        ),
    ]


# ---------------------------------------------------------------------------
# Baseline tests (preserved)
# ---------------------------------------------------------------------------


def test_validator_valid_query():
    """Test that valid SELECT queries pass validation."""
    validator = SQLValidator()
    query = "SELECT * FROM patients WHERE id = 1"
    assert validator.validate_query(query) is True


def test_validator_prohibited_drop():
    """Test that DROP statements are rejected."""
    validator = SQLValidator()
    query = "DROP TABLE patients"
    with pytest.raises(SecurityError):
        validator.validate_query(query)


def test_validator_prohibited_delete():
    """Test that DELETE statements are rejected."""
    validator = SQLValidator()
    query = "DELETE FROM patients WHERE id = 1"
    with pytest.raises(SecurityError):
        validator.validate_query(query)


def test_validator_prohibited_update():
    """Test that UPDATE statements are rejected."""
    validator = SQLValidator()
    query = "UPDATE patients SET name = 'hacker'"
    with pytest.raises(SecurityError):
        validator.validate_query(query)


def test_validator_case_insensitive():
    """Test that prohibited statement detection is case-insensitive."""
    validator = SQLValidator()
    query = "drop table patients"
    with pytest.raises(SecurityError):
        validator.validate_query(query)


def test_validator_embedded_keyword():
    """Test that column names containing keywords are allowed."""
    validator = SQLValidator()
    query = "SELECT update_date FROM patients"
    assert validator.validate_query(query) is True


def test_validator_empty_query():
    """Test that empty queries are rejected."""
    validator = SQLValidator()
    with pytest.raises(SecurityError):
        validator.validate_query("")
    with pytest.raises(SecurityError):
        validator.validate_query("   ")
    with pytest.raises(SecurityError):
        validator.validate_query("-- just a comment")


def test_validator_schema_validation():
    """Test table validation against schema elements."""
    schema = [
        SchemaElement(name="patients", type="table"),
        SchemaElement(name="visits", type="table"),
    ]
    validator = SQLValidator(schema)

    assert validator.validate_schema("SELECT * FROM patients") is True

    with pytest.raises(SecurityError):
        validator.validate_schema("SELECT * FROM hackers")


def test_validator_complexity():
    """Test query complexity validation."""
    validator = SQLValidator()

    query = "SELECT * FROM t1 JOIN t2 ON t1.id = t2.id"
    assert validator.validate_complexity(query) is True

    # Too many JOINs
    query = (
        "SELECT * FROM t1 JOIN t2 ON x JOIN t3 ON x JOIN t4 ON x "
        "JOIN t5 ON x JOIN t6 ON x JOIN t7 ON x"
    )
    with pytest.raises(SecurityError):
        validator.validate_complexity(query)

    # Too many SELECTs (subqueries)
    query = "SELECT * FROM (SELECT * FROM (SELECT * FROM (SELECT * FROM t)))"
    with pytest.raises(SecurityError):
        validator.validate_complexity(query)


def test_validator_result_limit():
    """Test result limit enforcement."""
    validator = SQLValidator()

    assert validator.enforce_result_limit("SELECT TOP 10 * FROM t") is True
    assert validator.enforce_result_limit("SELECT * FROM t LIMIT 10") is True
    assert validator.enforce_result_limit("SELECT COUNT(*) FROM t") is True

    with pytest.raises(SecurityError):
        validator.enforce_result_limit("SELECT * FROM t")


def test_validator_json_schema_loading():
    """Test loading schema from JSON file."""
    schema_data = {
        "Patients": {
            "columns": [
                {"name": "PatientID", "type": "INTEGER"},
                {"name": "FirstName", "type": "TEXT"},
                {"name": "LastName", "type": "TEXT"},
            ],
            "foreign_keys": [],
        },
        "Visits": {
            "columns": [
                {"name": "VisitID", "type": "INTEGER"},
                {"name": "PatientID", "type": "INTEGER"},
                {"name": "VisitDate", "type": "DATE"},
            ],
            "foreign_keys": [],
        },
    }

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False
    ) as f:
        json.dump(schema_data, f)
        temp_path = f.name

    try:
        validator = SQLValidator(schema_json_path=temp_path)

        assert "PATIENTS" in validator.table_names
        assert "VISITS" in validator.table_names
        assert "PATIENTID" in validator.column_map["PATIENTS"]
        assert "FIRSTNAME" in validator.column_map["PATIENTS"]
        assert "VISITID" in validator.column_map["VISITS"]

        assert validator.validate_schema("SELECT * FROM Patients") is True

        with pytest.raises(SecurityError):
            validator.validate_schema("SELECT * FROM NonExistent")
    finally:
        os.unlink(temp_path)


def test_validator_column_validation():
    """Test column validation against schema."""
    schema = [
        SchemaElement(name="patients", type="table"),
        SchemaElement(
            name="patients.id",
            type="column",
            metadata={"table": "patients", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="patients.name",
            type="column",
            metadata={"table": "patients", "dtype": "TEXT"},
        ),
    ]
    validator = SQLValidator(schema)

    assert (
        validator.validate_columns(
            "SELECT patients.id, patients.name FROM patients"
        )
        is True
    )

    with pytest.raises(SecurityError):
        validator.validate_columns("SELECT patients.nonexistent FROM patients")


def test_validator_json_schema_invalid_file():
    """Test that invalid JSON schema file raises SecurityError."""
    with pytest.raises(SecurityError):
        SQLValidator(schema_json_path="/nonexistent/path/schema.json")


# ---------------------------------------------------------------------------
# C1: AST Allowlist & Injection Bypass Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malicious_sql,dialect",
    [
        # Stacked batches
        ("SELECT TOP 1 * FROM Patients; DROP TABLE Patients", "tsql"),
        ("SELECT TOP 1 * FROM Patients; SELECT TOP 1 * FROM Patients", "tsql"),
        ("SELECT * FROM Patients LIMIT 1;;", "sqlite"),
        # SELECT INTO table creation
        ("SELECT TOP 1 * INTO new_tbl FROM Patients", "tsql"),
        # Dynamic execution / T-SQL admin & DoS
        ("EXEC('DR' + 'OP TABLE Patients') -- LIMIT 1", "tsql"),
        ("EXECUTE sp_executesql N'SELECT 1'", "tsql"),
        ("DECLARE @q VARCHAR(100); EXEC(@q)", "tsql"),
        ("WAITFOR DELAY '00:00:10'", "tsql"),
        ("DBCC CHECKDB", "tsql"),
        ("SHUTDOWN", "tsql"),
        ("BACKUP DATABASE db TO DISK = 'x.bak'", "tsql"),
        ("RESTORE DATABASE db FROM DISK = 'x.bak'", "tsql"),
        (
            "SELECT TOP 1 * FROM OPENROWSET('SQLNCLI', 'x', 'SELECT 1')",
            "tsql",
        ),
        (
            "SELECT TOP 1 * FROM OPENDATASOURCE('SQLNCLI', 'Data Source=x').db.dbo.t",
            "tsql",
        ),
        ("SELECT TOP 1 xp_cmdshell('whoami')", "tsql"),
        ("SELECT TOP 1 xp_dirtree('C:\\')", "tsql"),
        ("SELECT TOP 1 sp_configure('xp_cmdshell', 1)", "tsql"),
        # SQLite write / filesystem / config
        ("REPLACE INTO Patients VALUES (1, 'a', 'active')", "sqlite"),
        ("ATTACH DATABASE 'evil.db' AS ext", "sqlite"),
        ("PRAGMA writable_schema = ON", "sqlite"),
        ("VACUUM", "sqlite"),
        ("SELECT load_extension('evil.so') LIMIT 1", "sqlite"),
        # DML/DDL/DCL
        ("INSERT INTO Patients (id) VALUES (1)", "tsql"),
        ("MERGE INTO Patients USING Visits ON 1=1 WHEN MATCHED THEN DELETE", "tsql"),
        ("TRUNCATE TABLE Patients", "tsql"),
        ("GRANT SELECT ON Patients TO public", "tsql"),
        ("REVOKE SELECT ON Patients FROM public", "tsql"),
    ],
)
def test_validator_blocks_injection_and_write_bypasses(malicious_sql, dialect):
    """Ensure AST allowlist blocks all known write, admin, and stacked bypasses."""
    validator = SQLValidator(dialect=dialect)
    with pytest.raises(SecurityError):
        validator.validate_query(malicious_sql)


def test_validator_allows_keywords_in_string_literals_and_trailing_semicolon(
    sample_schema,
):
    """Keywords inside string literals and a single trailing semicolon are allowed."""
    validator = SQLValidator(sample_schema, dialect="tsql")
    query = (
        "SELECT TOP 10 id, name FROM Patients "
        "WHERE status = 'update' AND name <> 'DROP TABLE';"
    )
    assert validator.validate(query) is True


# ---------------------------------------------------------------------------
# H2: Schema Validation Bypasses, CTEs, Views, Quoted & Qualified Names
# ---------------------------------------------------------------------------


def test_validator_schema_blocks_quoted_bracket_comment_comma_and_subquery_bypasses(
    sample_schema,
):
    """Schema AST check blocks bracketed, quoted, commented, comma-join, and system tables."""
    tsql_val = SQLValidator(sample_schema, dialect="tsql")
    sqlite_val = SQLValidator(sample_schema, dialect="sqlite")

    for bad_query in [
        "SELECT TOP 10 * FROM [sqlite_master]",
        "SELECT TOP 10 * FROM/**/sqlite_master",
        "SELECT TOP 10 * FROM Patients, sqlite_master",
        "SELECT TOP 10 * FROM (SELECT * FROM sqlite_master) sub",
        "SELECT TOP 10 * FROM master.dbo.sysobjects",
        "SELECT TOP 10 * FROM sys.tables",
        "SELECT TOP 10 * FROM information_schema.tables",
        "SELECT TOP 10 * FROM ext.Patients",
    ]:
        with pytest.raises(SecurityError, match="invalid"):
            tsql_val.validate_schema(bad_query)

    with pytest.raises(SecurityError):
        sqlite_val.validate_schema('SELECT * FROM "sqlite_master" LIMIT 10')


def test_validator_schema_allows_ctes_dbo_views_and_extract(sample_schema):
    """Valid CTEs, dbo.Table, views, and EXTRACT(YEAR FROM col) pass schema check."""
    validator = SQLValidator(sample_schema, dialect="tsql")

    assert (
        validator.validate(
            "WITH recent AS (SELECT id FROM Patients) "
            "SELECT TOP 10 id FROM recent"
        )
        is True
    )
    assert (
        validator.validate("SELECT TOP 10 id FROM dbo.Patients") is True
    )
    assert (
        validator.validate("SELECT TOP 10 id FROM ActivePatients") is True
    )
    assert (
        validator.validate(
            "SELECT TOP 10 EXTRACT(YEAR FROM visit_date) AS yr FROM Visits"
        )
        is True
    )


def test_validator_schema_fails_closed_when_required_or_empty():
    """Fail closed when require_schema=True or empty schema list is given."""
    val_required = SQLValidator(require_schema=True)
    with pytest.raises(SecurityError):
        val_required.validate_schema("SELECT TOP 10 * FROM Patients")

    val_empty_list = SQLValidator(schema_elements=[])
    with pytest.raises(SecurityError):
        val_empty_list.validate_schema("SELECT TOP 10 * FROM Patients")


# ---------------------------------------------------------------------------
# M8 / M11: Column Validation, Schema Element Ordering, Malformed JSON
# ---------------------------------------------------------------------------


def test_validator_column_alias_and_literal_handling(sample_schema):
    """Alias-qualified columns are validated; string literals are ignored."""
    validator = SQLValidator(sample_schema, dialect="tsql")

    # Valid aliased column
    assert (
        validator.validate(
            "SELECT TOP 10 p.id, p.name FROM Patients AS p"
        )
        is True
    )

    # Invalid aliased column must be rejected
    with pytest.raises(SecurityError):
        validator.validate_columns(
            "SELECT TOP 10 p.nonexistent FROM Patients AS p"
        )

    # Invalid unqualified column must be rejected
    with pytest.raises(SecurityError):
        validator.validate_columns(
            "SELECT TOP 10 bogus_col FROM Patients"
        )

    # String literal containing 'Table.ext' must NOT trigger false positive
    assert (
        validator.validate(
            "SELECT TOP 10 'Patients.csv' AS filename, id FROM Patients"
        )
        is True
    )

    # Projection alias in ORDER BY must be allowed
    assert (
        validator.validate(
            "SELECT TOP 10 name, COUNT(*) AS cnt FROM Patients "
            "GROUP BY name ORDER BY cnt"
        )
        is True
    )


def test_validator_column_before_table_does_not_overwrite():
    """Columns listed before their table element must not be overwritten."""
    schema = [
        SchemaElement(
            name="Patients.id",
            type="column",
            metadata={"table": "Patients", "dtype": "INTEGER"},
        ),
        SchemaElement(name="Patients", type="table"),
        SchemaElement(name="PatientView", type="view"),
    ]
    validator = SQLValidator(schema)
    assert "PATIENTS" in validator.table_names
    assert "PATIENTVIEW" in validator.table_names
    assert "ID" in validator.column_map["PATIENTS"]


def test_validator_json_schema_rejects_malformed_types():
    """Malformed JSON schema files (e.g., list root) raise SecurityError cleanly."""
    for payload in [
        [{"name": "Patients"}],  # list instead of dict
        {"Patients": "not_a_dict"},
        {"Patients": {"columns": "not_a_list"}},
        {"Patients": {"columns": [{"type": "INTEGER"}]}},  # missing name
    ]:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump(payload, f)
            temp_path = f.name
        try:
            with pytest.raises(SecurityError):
                SQLValidator(schema_json_path=temp_path)
        finally:
            os.unlink(temp_path)


# ---------------------------------------------------------------------------
# M8: Complexity & Recursive CTE Checks
# ---------------------------------------------------------------------------


def test_validator_complexity_blocks_comma_joins_recursive_ctes_and_length():
    """Reject comma-join Cartesian DoS, explicit/implicit recursive CTEs, and oversized SQL."""
    tsql_val = SQLValidator(dialect="tsql", max_joins=5)
    sqlite_val = SQLValidator(dialect="sqlite", max_joins=5)

    # 6 implicit comma-joins (7 tables) exceeds max_joins=5
    with pytest.raises(SecurityError):
        sqlite_val.validate_complexity(
            "SELECT * FROM a, b, c, d, e, f, g LIMIT 10"
        )

    # Explicit WITH RECURSIVE
    with pytest.raises(SecurityError, match="Recursive"):
        sqlite_val.validate_complexity(
            "WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM r) "
            "SELECT * FROM r LIMIT 10"
        )

    # Implicit T-SQL self-referencing recursive CTE
    with pytest.raises(SecurityError, match="Recursive"):
        tsql_val.validate_complexity(
            "WITH r(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM r) "
            "SELECT TOP 10 * FROM r"
        )

    # Mutually recursive CTEs
    with pytest.raises(SecurityError, match="Recursive"):
        tsql_val.validate_complexity(
            "WITH a AS (SELECT * FROM b), b AS (SELECT * FROM a) "
            "SELECT TOP 10 * FROM a"
        )

    # Oversized query
    huge_sql = "SELECT TOP 10 * FROM Patients WHERE name = '" + ("a" * 10001) + "'"
    with pytest.raises(SecurityError, match="maximum length"):
        tsql_val.validate_complexity(huge_sql)


# ---------------------------------------------------------------------------
# H1: Result Limit Bypass Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bypass_sql,dialect",
    [
        ("SELECT 'Stop' FROM Patients", "tsql"),
        ("SELECT * FROM Patients -- LIMIT 1", "sqlite"),
        ("SELECT * FROM Patients LIMIT 999999999", "sqlite"),
        ("SELECT TOP 10001 * FROM Patients", "tsql"),
        ("SELECT TOP 0 * FROM Patients", "tsql"),
        ("SELECT TOP 100 PERCENT * FROM Patients", "tsql"),
        ("SELECT * FROM (SELECT * FROM Patients LIMIT 10) sub", "sqlite"),
        ("SELECT id, COUNT(*) OVER() FROM Patients", "tsql"),
        ("SELECT COUNT(*) OVER() FROM Patients", "tsql"),
        ("SELECT status, COUNT(*) FROM Patients GROUP BY status", "tsql"),
        ("SELECT id FROM Patients UNION SELECT id FROM Visits", "sqlite"),
    ],
)
def test_validator_result_limit_blocks_all_bypasses(bypass_sql, dialect):
    """Reject all known enforce_result_limit() bypasses."""
    validator = SQLValidator(dialect=dialect, max_rows=10000)
    with pytest.raises(SecurityError):
        validator.enforce_result_limit(bypass_sql)


def test_validator_result_limit_allows_valid_bounds_and_scalar_aggregates():
    """Allow valid TOP/LIMIT/FETCH <= max_rows and single-row scalar aggregates."""
    validator = SQLValidator(dialect="tsql", max_rows=100)

    assert validator.enforce_result_limit("SELECT TOP 100 * FROM Patients") is True
    assert validator.enforce_result_limit("SELECT TOP (50) * FROM Patients") is True
    assert validator.enforce_result_limit("SELECT * FROM Patients LIMIT 50") is True
    assert (
        validator.enforce_result_limit(
            "SELECT * FROM Patients ORDER BY id OFFSET 0 ROWS FETCH NEXT 25 ROWS ONLY"
        )
        is True
    )
    assert validator.enforce_result_limit("SELECT COUNT(*) FROM Patients") is True
    assert (
        validator.enforce_result_limit(
            "SELECT COUNT(*) AS total, MAX(id) AS max_id FROM Patients"
        )
        is True
    )
    assert (
        validator.enforce_result_limit(
            "SELECT id FROM Patients UNION SELECT id FROM Visits LIMIT 10"
        )
        is True
    )
