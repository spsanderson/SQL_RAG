"""
SQL Parser Service.

Extracts SQL queries from LLM responses, handling various formats
including markdown code blocks, LLM control tokens, and raw text.
"""
import re
from typing import Any


class SQLParser:
    """Parses SQL queries from LLM responses."""

    # Reasoning blocks emitted by reasoning models (e.g. DeepSeek, Qwen)
    _THINK_BLOCK_RE = re.compile(
        r"<\s*think\s*>.*?<\s*/\s*think\s*>",
        re.DOTALL | re.IGNORECASE,
    )

    # Known LLM control tags only — NEVER strip arbitrary <...> which would
    # corrupt SQL comparison operators such as <>, <= ... >=, <, and >.
    _CONTROL_TAG_RE = re.compile(
        r"</?\s*(?:start_of_turn|end_of_turn|bos|eos|im_start|im_end|"
        r"s|think|pad|unk|eot)\s*>"
        r"|<\|[a-zA-Z0-9_]+\|>",
        re.IGNORECASE,
    )

    # Known SQL dialect tags for fenced code blocks
    _SQL_LANG_GROUP = (
        r"(?:sql|t-?sql|sqlite3?|mssql|postgresql|postgres|mysql|mariadb|"
        r"oracle|plsql)"
    )

    # Closed SQL-tagged markdown fence (supports CRLF, trailing spaces, inline)
    _CLOSED_SQL_FENCE_RE = re.compile(
        rf"```[ \t]*{_SQL_LANG_GROUP}[ \t]*(?:\r?\n|[ \t]+)(.*?)```",
        re.DOTALL | re.IGNORECASE,
    )

    # Closed generic markdown fence with newline (optional language tag)
    _CLOSED_GENERIC_FENCE_RE = re.compile(
        r"```[ \t]*[a-zA-Z0-9_-]*[ \t]*\r?\n(.*?)```",
        re.DOTALL,
    )

    # Closed inline generic markdown fence (e.g., ```SELECT 1```)
    _CLOSED_INLINE_FENCE_RE = re.compile(
        r"```[ \t]*(.*?)```",
        re.DOTALL,
    )

    # Unclosed SQL-tagged markdown fence (e.g., truncated generation)
    _UNCLOSED_SQL_FENCE_RE = re.compile(
        rf"```[ \t]*{_SQL_LANG_GROUP}[ \t]*(?:\r?\n|[ \t]+)(.*)$",
        re.DOTALL | re.IGNORECASE,
    )

    # Unclosed generic markdown fence with newline
    _UNCLOSED_GENERIC_FENCE_RE = re.compile(
        r"```[ \t]*[a-zA-Z0-9_-]*[ \t]*\r?\n(.*)$",
        re.DOTALL,
    )

    # Unclosed inline generic markdown fence
    _UNCLOSED_INLINE_FENCE_RE = re.compile(
        r"```[ \t]*(.*)$",
        re.DOTALL,
    )

    # Leading label prefixes like "SQL Query:" or "SQL:"
    _PREFIX_RE = re.compile(
        r"^(?:sql\s+query|sql)\s*:\s*",
        re.IGNORECASE,
    )

    # Quoted or bare NO_SQL sentinel (e.g., "NO_SQL", 'NO_SQL', `NO_SQL`)
    _NO_SQL_RE = re.compile(
        r"""^[\s"'`]*NO_SQL[\s"'`.;]*$""",
        re.IGNORECASE,
    )

    def parse(self, llm_response: Any) -> str:
        """
        Extract the SQL query from the LLM response.

        Handles multiple formats:
        - Markdown SQL code blocks (```sql, ```SQL, ```tsql, ```sqlite, etc.)
        - Generic, inline, and truncated (unclosed) markdown code blocks
        - Raw text with optional "SQL Query:" / "SQL:" prefix
        - Known LLM control tags (<start_of_turn>, <eos>, <|im_end|>, etc.)
        - Quoted or bare NO_SQL sentinel values

        Preserves all valid SQL comparison operators (<>, <=, >=, <, >).

        Args:
            llm_response: The raw response from the LLM.

        Returns:
            The extracted SQL query string, "NO_SQL", or "" if input is empty
            or not a string.
        """
        if not isinstance(llm_response, str):
            return ""

        # Strip reasoning blocks and known control tags first
        text = self._strip_control_tags(llm_response)
        if not text:
            return ""

        extracted = self._extract_from_fences(text)
        cleaned = extracted if extracted is not None else text

        # Remove leading "SQL Query:" / "SQL:" prefix if present
        cleaned = self._PREFIX_RE.sub("", cleaned.strip()).strip()

        # Strip any known control tags that may have appeared inside a fence
        cleaned = self._strip_control_tags(cleaned)

        # Normalize quoted or bare NO_SQL sentinel
        if self._NO_SQL_RE.match(cleaned):
            return "NO_SQL"

        return cleaned

    def _strip_control_tags(self, text: str) -> str:
        """Remove reasoning blocks and known LLM control tags only."""
        cleaned = self._THINK_BLOCK_RE.sub("", text)
        cleaned = self._CONTROL_TAG_RE.sub("", cleaned)
        return cleaned.strip()

    def _extract_from_fences(self, text: str) -> Any:
        """Extract content from closed or unclosed markdown code fences."""
        for pattern in (
            self._CLOSED_SQL_FENCE_RE,
            self._CLOSED_GENERIC_FENCE_RE,
            self._CLOSED_INLINE_FENCE_RE,
            self._UNCLOSED_SQL_FENCE_RE,
            self._UNCLOSED_GENERIC_FENCE_RE,
            self._UNCLOSED_INLINE_FENCE_RE,
        ):
            match = pattern.search(text)
            if match:
                return match.group(1).strip()
        return None
