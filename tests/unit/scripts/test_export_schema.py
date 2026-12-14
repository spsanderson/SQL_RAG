"""
Unit tests for scripts/export_schema.py, scripts/setup_demo.py,
and scripts/setup_healthyr_demo.py.
"""
import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from scripts.export_schema import (
    build_schema_export,
    export_schema,
    main as export_main,
)
from scripts.setup_demo import create_sample_data, main as setup_demo_main
from scripts.setup_healthyr_demo import (
    ingest_healthyr_data,
    main as setup_healthyr_main,
)
from src.database.models import DatabaseConfig, SchemaElement
from src.validation import SQLValidator


def test_build_schema_export_compatible_with_sql_validator(tmp_path):
    """H20: Exported JSON format loads cleanly into SQLValidator._load_from_json."""
    elements = [
        SchemaElement(
            name="Patients.PatientID",
            type="column",
            metadata={"table": "Patients", "dtype": "INTEGER"},
        ),
        SchemaElement(name="Patients", type="table", metadata=None),
        SchemaElement(
            name="Patients.FirstName",
            type="column",
            metadata={"table": "Patients", "dtype": "TEXT"},
        ),
        SchemaElement(name="ActiveVisits", type="view", metadata=None),
        SchemaElement(
            name="ActiveVisits.VisitID",
            type="column",
            metadata={"table": "ActiveVisits", "dtype": "INTEGER"},
        ),
    ]

    exported = build_schema_export(elements)
    assert exported == {
        "Patients": {
            "columns": [
                {"name": "PatientID", "type": "INTEGER"},
                {"name": "FirstName", "type": "TEXT"},
            ],
            "foreign_keys": [],
        },
        "ActiveVisits": {
            "columns": [{"name": "VisitID", "type": "INTEGER"}],
            "foreign_keys": [],
        },
    }

    out_path = tmp_path / "schema.json"
    out_path.write_text(json.dumps(exported), encoding="utf-8")

    validator = SQLValidator(schema_json_path=str(out_path))
    assert "PATIENTS" in validator.table_names
    assert "ACTIVEVISITS" in validator.table_names
    assert {"PATIENTID", "FIRSTNAME"} == validator.column_map["PATIENTS"]


@patch("scripts.export_schema.ConnectionPool")
@patch("scripts.export_schema.SchemaLoader")
def test_export_schema_writes_utf8_json_and_exits_nonzero_on_failure(
    mock_loader_cls, mock_pool_cls, tmp_path
):
    """export_schema writes UTF-8 JSON and returns False on DB failure."""
    mock_pool = MagicMock()
    mock_pool.get_adapter().validate_connection.return_value = True
    mock_pool_cls.return_value = mock_pool

    mock_loader = MagicMock()
    mock_loader.load_schema.return_value = [
        SchemaElement(name="Patients", type="table"),
        SchemaElement(
            name="Patients.ID",
            type="column",
            metadata={"table": "Patients", "dtype": "INT"},
        ),
    ]
    mock_loader_cls.return_value = mock_loader

    output_file = tmp_path / "exported_schema.json"
    db_cfg = DatabaseConfig(
        host="localhost", database="demo.db", username="", password="", type="sqlite"
    )
    assert export_schema(db_cfg, str(output_file)) is True
    data = json.loads(output_file.read_text(encoding="utf-8"))
    assert "Patients" in data
    assert data["Patients"]["columns"] == [{"name": "ID", "type": "INT"}]

    # Connection failure -> False & CLI exits 1
    mock_pool.get_adapter().validate_connection.return_value = False
    assert export_schema(db_cfg, str(output_file)) is False

    with patch("scripts.export_schema.load_dotenv"), pytest.raises(
        SystemExit
    ) as exc_info:
        export_main(
            [
                "--type",
                "sqlite",
                "--database",
                "demo.db",
                "--output",
                str(output_file),
            ]
        )
    assert exc_info.value.code == 1


def test_setup_demo_creates_tables_without_mutating_env(monkeypatch, tmp_path):
    """setup_demo creates sample SQLite tables and does not mutate os.environ."""
    db_file = tmp_path / "demo.db"
    vec_dir = tmp_path / "vec"
    monkeypatch.delenv("DB_TYPE", raising=False)
    monkeypatch.delenv("DB_NAME", raising=False)

    create_sample_data(str(db_file))
    with sqlite3.connect(str(db_file)) as conn:
        patient_count = conn.execute("SELECT COUNT(*) FROM Patients").fetchone()[0]
        visit_count = conn.execute("SELECT COUNT(*) FROM Visits").fetchone()[0]
    conn.close()
    assert patient_count == 3
    assert visit_count == 4

    with patch("scripts.setup_demo.ingest_schema", return_value=True) as mock_ing:
        setup_demo_main(
            ["--db-name", str(db_file), "--persist-dir", str(vec_dir)]
        )
        mock_ing.assert_called_once()

    assert "DB_TYPE" not in monkeypatch._setattr  # env was not mutated
    import os

    assert os.getenv("DB_TYPE") is None
    assert os.getenv("DB_NAME") is None


def test_setup_healthyr_demo_fails_fast_when_rda_missing(tmp_path):
    """H20: setup_healthyr_demo fails fast with non-zero exit if --rda-path missing."""
    missing_rda = str(tmp_path / "nonexistent.rda")

    with pytest.raises(FileNotFoundError):
        ingest_healthyr_data(str(tmp_path / "demo.db"), missing_rda)

    with patch("scripts.setup_healthyr_demo.ingest_schema") as mock_ingest:
        with pytest.raises(SystemExit) as exc_info:
            setup_healthyr_main(
                [
                    "--db-name",
                    str(tmp_path / "demo.db"),
                    "--rda-path",
                    missing_rda,
                    "--persist-dir",
                    str(tmp_path / "vec"),
                ]
            )
        assert exc_info.value.code == 1
        mock_ingest.assert_not_called()
