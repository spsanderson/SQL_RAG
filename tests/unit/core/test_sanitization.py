"""
Unit tests for shared error and diagnostic sanitization (src/core/sanitization.py).
"""

from src.core.exceptions import (
    ConfigurationError,
    DatabaseError,
    LLMGenerationError,
    SecurityError,
)
from src.core.sanitization import redact_diagnostic_text, sanitize_error_message


def test_sanitize_error_message_preserves_existing_contexts_and_exceptions():
    """Preserve existing behavior for config/init contexts, SecurityError, and LLM errors."""
    cfg_msg = sanitize_error_message(
        ConfigurationError("bad db password"), context="config"
    )
    assert "configuration error" in cfg_msg.lower()
    assert "password" not in cfg_msg.lower()

    init_msg = sanitize_error_message(RuntimeError("10.0.0.5 failed"), context="init")
    assert "initialize" in init_msg.lower()
    assert "10.0.0.5" not in init_msg

    sec_msg = sanitize_error_message(SecurityError("DROP TABLE Patients blocked"))
    assert "security validation" in sec_msg.lower()
    assert "DROP" not in sec_msg
    assert "Patients" not in sec_msg

    llm_msg = sanitize_error_message(
        LLMGenerationError("http://10.0.0.1:11434 timeout")
    )
    assert "language model" in llm_msg.lower()
    assert "10.0.0.1" not in llm_msg


def test_sanitize_error_message_hides_database_error_and_cause():
    """DatabaseError and its __cause__ never leak SQL, IPs, paths, retry hints, or PHI."""
    cause = RuntimeError(
        "pyodbc.ProgrammingError: [42S02] Invalid object 'dbo.Patients' "
        "on 10.0.0.5 C:/db/prod.db SSN='123-45-6789' [SQL: SELECT * FROM Patients]"
    )
    err = DatabaseError("Database query execution failed.")
    err.__cause__ = cause

    msg = sanitize_error_message(err)
    assert "database" in msg.lower()
    for forbidden in (
        "pyodbc",
        "42S02",
        "Patients",
        "10.0.0.5",
        "prod.db",
        "123-45-6789",
        "SELECT",
        "attempt",
    ):
        assert forbidden not in msg


def test_sanitize_error_message_handles_string_substrings_and_fallback():
    """String error payloads matching known categories are sanitized without echo."""
    sec_str = sanitize_error_message(
        "Security violation: invalid column SecretCol in Patients"
    )
    assert "security validation" in sec_str.lower()
    assert "SecretCol" not in sec_str

    llm_str = sanitize_error_message("Generation failed: http://internal-host:11434")
    assert "language model" in llm_str.lower()
    assert "internal-host" not in llm_str

    db_str = sanitize_error_message(
        "Query execution failed after 3 attempt(s): sqlite3.OperationalError on /var/data/phi.db"
    )
    assert "database" in db_str.lower()
    assert "sqlite3" not in db_str
    assert "phi.db" not in db_str
    assert "attempt" not in db_str

    generic = sanitize_error_message(RuntimeError("unexpected 192.168.1.99"))
    assert "192.168.1.99" not in generic
    assert "unable to process" in generic.lower()

    none_msg = sanitize_error_message(None)
    assert "unable to process" in none_msg.lower()


def test_redact_diagnostic_text_redacts_literals_params_secrets_and_numbers():
    """Diagnostic redactor strips SQL literals, params, connection secrets, and >=4 digit nums."""
    raw = (
        "Driver={ODBC};Server=10.0.0.5;Pwd=MySecretPass!; "
        "mssql+pyodbc://reader:TopSecret99@dbhost:1433/prod "
        "[SQL: SELECT * FROM Patients WHERE LastName = 'Smith' AND MRN = 'MRN''9988'] "
        "[parameters: ('Smith', 987654321)] patient_id=12345 code=42"
    )
    redacted = redact_diagnostic_text(raw, max_chars=500)

    assert "MySecretPass!" not in redacted
    assert "TopSecret99" not in redacted
    assert "Smith" not in redacted
    assert "MRN''9988" not in redacted
    assert "987654321" not in redacted
    assert "12345" not in redacted
    assert "1433" not in redacted
    assert "'<REDACTED>'" in redacted
    assert "<NUM>" in redacted
    # Short numbers (< 4 digits) remain intact for diagnostic utility
    assert "code=42" in redacted


def test_redact_diagnostic_text_redacts_before_truncation_and_handles_edge_cases():
    """Redaction happens before truncation so bounded output stays safe and <= max_chars."""
    assert redact_diagnostic_text(None) == ""
    assert redact_diagnostic_text("") == ""
    assert redact_diagnostic_text("anything", max_chars=0) == ""

    raw = "Error near 'VerySensitivePatientName' " + ("x" * 200) + " id=123456"
    truncated = redact_diagnostic_text(raw, max_chars=40)
    assert len(truncated) <= 40
    assert "VerySensitivePatientName" not in truncated
    assert "'<REDACTED>'" in truncated
