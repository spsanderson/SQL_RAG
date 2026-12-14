"""
Unit and regression tests for SQLParser.
"""
import pytest

from src.llm.sql_parser import SQLParser


@pytest.fixture
def parser():
    return SQLParser()


def test_parse_markdown_sql(parser):
    response = "Here is the query:\n```sql\nSELECT * FROM table\n```"
    assert parser.parse(response) == "SELECT * FROM table"


def test_parse_markdown_case_insensitive_and_dialects(parser):
    for tag in ("SQL", "tsql", "T-SQL", "sqlite", "SQLITE3", "mssql", "postgres"):
        response = f"```{tag}   \r\nSELECT TOP 10 * FROM Patients\r\n```"
        assert parser.parse(response) == "SELECT TOP 10 * FROM Patients"


def test_parse_markdown_generic_and_crlf(parser):
    response = "```\r\nSELECT * FROM table\r\n```"
    assert parser.parse(response) == "SELECT * FROM table"


def test_parse_markdown_inline_fence(parser):
    assert parser.parse("```sql SELECT 1 FROM Users ```") == "SELECT 1 FROM Users"
    assert parser.parse("```SELECT 1 FROM Users```") == "SELECT 1 FROM Users"


def test_parse_unclosed_truncated_fence(parser):
    response = "```sql\nSELECT TOP 10 PatientID FROM Patients WHERE Age >= 18"
    assert (
        parser.parse(response)
        == "SELECT TOP 10 PatientID FROM Patients WHERE Age >= 18"
    )

    generic_unclosed = "```\nSELECT * FROM Visits LIMIT 10"
    assert parser.parse(generic_unclosed) == "SELECT * FROM Visits LIMIT 10"


def test_parse_raw(parser):
    response = "SELECT * FROM table"
    assert parser.parse(response) == "SELECT * FROM table"


def test_parse_prefix(parser):
    assert parser.parse("SQL Query: SELECT * FROM table") == "SELECT * FROM table"
    assert parser.parse("sql: SELECT * FROM table") == "SELECT * FROM table"


def test_parse_strips_only_known_llm_control_tags(parser):
    response = "<start_of_turn>SELECT * FROM table<end_of_turn>"
    assert parser.parse(response) == "SELECT * FROM table"

    response_im = "<|im_start|>SELECT 1 FROM Users<|im_end|>"
    assert parser.parse(response_im) == "SELECT 1 FROM Users"

    response_bos = "<bos><s>SELECT 1 FROM Users</s><eos>"
    assert parser.parse(response_bos) == "SELECT 1 FROM Users"


def test_parse_strips_think_blocks(parser):
    response = (
        "<think>Let me consider `SELECT * FROM wrong` first.</think>\n"
        "```sql\nSELECT TOP 5 * FROM Patients\n```"
    )
    assert parser.parse(response) == "SELECT TOP 5 * FROM Patients"


def test_parse_preserves_sql_comparison_operators_regression(parser):
    """Regression test for C4: <>, <= ... >=, <, > MUST NOT be stripped."""
    neq_query = "SELECT * FROM Patients WHERE status <> 'Discharged'"
    assert parser.parse(neq_query) == neq_query

    range_query = (
        "SELECT TOP 100 * FROM Visits WHERE cost <= 100 AND cost >= 50"
    )
    assert parser.parse(range_query) == range_query

    strict_range = (
        "SELECT * FROM Visits WHERE age < 65 AND age > 18 AND score <> 0"
    )
    assert parser.parse(strict_range) == strict_range

    with_control_tags = (
        "<start_of_turn>SELECT * FROM Visits "
        "WHERE cost <= 100 AND cost >= 50 AND status <> 'X'<end_of_turn>"
    )
    assert (
        parser.parse(with_control_tags)
        == "SELECT * FROM Visits WHERE cost <= 100 AND cost >= 50 AND status <> 'X'"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "NO_SQL",
        "no_sql",
        '"NO_SQL"',
        "'NO_SQL'",
        "`NO_SQL`",
        '  "NO_SQL"  ',
        "```sql\n\"NO_SQL\"\n```",
        "SQL Query: 'NO_SQL'",
    ],
)
def test_parse_normalizes_no_sql(parser, raw):
    assert parser.parse(raw) == "NO_SQL"


def test_parse_does_not_mangle_select_containing_no_sql_literal(parser):
    query = "SELECT 'NO_SQL' AS status"
    assert parser.parse(query) == query


@pytest.mark.parametrize("bad_input", [None, 123, ["SELECT 1"], {"sql": "1"}, ""])
def test_parse_handles_none_and_non_string_cleanly(parser, bad_input):
    assert parser.parse(bad_input) == ""
