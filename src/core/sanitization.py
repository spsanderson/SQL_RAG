"""
Shared Error and Diagnostic Sanitization Helpers.

Ensures user-facing UI/CLI error messages never expose database internals,
connection strings, file paths, internal retry hints, or PHI, while providing
bounded redaction for internal LLM diagnostic repair prompts.
"""

import re
from typing import Any, Optional

from .exceptions import DatabaseError, LLMGenerationError, SecurityError

_SAFE_CONFIG_MSG = "Application configuration error. Please contact an administrator."
_SAFE_INIT_MSG = (
    "Unable to initialize the application. "
    "Please check server logs and configuration."
)
_SAFE_SECURITY_MSG = (
    "Your request could not be completed because the generated query "
    "did not pass security validation. Please rephrase your question."
)
_SAFE_LLM_MSG = (
    "The language model service is currently unavailable. " "Please try again later."
)
_SAFE_DB_MSG = (
    "A database query error occurred. " "Please try again or contact an administrator."
)
_SAFE_GENERIC_MSG = (
    "Unable to process your request right now. "
    "Please try again or contact an administrator."
)

_URL_CREDS_RE = re.compile(r"(://[^:/\s@]+):([^@/\s]+)@")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|pwd|secret|token|api_key|apikey|access_key|auth_token)"
    r"\s*=\s*(?:\{[^}]*\}|'(?:''|[^'])*'|\"[^\"]*\"|[^;\s,\)\]]+)"
)
_BRACKET_PARAMS_RE = re.compile(r"(?i)(\[parameters:\s*)[^\]]*(\])")
_PARAMS_PAYLOAD_RE = re.compile(
    r"(?i)\b(parameters|params)\s*[:=]\s*(?:\{[^}]*\}|\([^)]*\)|\[[^\]]*\])"
)
_SINGLE_QUOTED_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")
_LONG_NUMERIC_RE = re.compile(r"\d{4,}")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_error_message(error: Any, context: str = "query") -> str:
    """
    Return a safe, user-facing error message without leaking internal or DB details.

    Args:
        error: Exception instance, error string, or None.
        context: Operation context ("query", "config", or "init").

    Returns:
        Generic user-safe error string.
    """
    if context == "config":
        return _SAFE_CONFIG_MSG
    if context == "init":
        return _SAFE_INIT_MSG

    if isinstance(error, SecurityError):
        return _SAFE_SECURITY_MSG
    if isinstance(error, DatabaseError):
        return _SAFE_DB_MSG
    if isinstance(error, LLMGenerationError):
        return _SAFE_LLM_MSG

    error_text = str(error).lower() if error is not None else ""
    if "security violation" in error_text:
        return _SAFE_SECURITY_MSG
    if "generation failed" in error_text:
        return _SAFE_LLM_MSG
    if "database query" in error_text or "query execution failed" in error_text:
        return _SAFE_DB_MSG

    return _SAFE_GENERIC_MSG


def redact_diagnostic_text(text: Optional[str], max_chars: int = 500) -> str:
    """
    Redact potentially sensitive values from diagnostic text before bounding length.

    Redacts connection-string secrets, parameter payloads, single-quoted SQL
    literals, and numeric sequences of 4 or more digits prior to truncation.

    Args:
        text: Raw diagnostic text or None.
        max_chars: Maximum output length in characters.

    Returns:
        Redacted, bounded diagnostic string.
    """
    if text is None or max_chars <= 0:
        return ""

    cleaned = str(text)
    if not cleaned:
        return ""

    cleaned = _URL_CREDS_RE.sub(r"\1:<REDACTED>@", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1=<REDACTED>", cleaned)
    cleaned = _BRACKET_PARAMS_RE.sub(r"\1<REDACTED>\2", cleaned)
    cleaned = _PARAMS_PAYLOAD_RE.sub(r"\1=<REDACTED>", cleaned)
    cleaned = _SINGLE_QUOTED_LITERAL_RE.sub("'<REDACTED>'", cleaned)
    cleaned = _LONG_NUMERIC_RE.sub("<NUM>", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()

    if len(cleaned) > max_chars:
        if max_chars > 3:
            return cleaned[: max_chars - 3] + "..."
        return cleaned[:max_chars]

    return cleaned
