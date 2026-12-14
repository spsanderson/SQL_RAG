"""
Schema Export Script.

Exports the database schema to a JSON file in the format expected by
``SQLValidator._load_from_json()``:
``{table_name: {"columns": [{"name": ..., "type": ...}], "foreign_keys": []}}``.
"""
import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

# Add project root to path when invoked as a standalone script
sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

from src.database.connection_pool import ConnectionPool
from src.database.models import DatabaseConfig, SchemaElement
from src.database.schema_loader import SchemaLoader


def _parse_port(raw_port: Optional[str], default: int = 1433) -> int:
    """Safely parse a port string, falling back to default when empty."""
    if raw_port is None or not str(raw_port).strip():
        return default
    try:
        return int(str(raw_port).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid DB_PORT value: '{raw_port}'") from exc


def build_schema_export(
    schema_elements: List[SchemaElement],
) -> Dict[str, Dict[str, Any]]:
    """
    Convert SchemaElement objects into SQLValidator-compatible JSON structure.

    Args:
        schema_elements: List of schema elements loaded from the database.

    Returns:
        Mapping of table/view names to ``{"columns": [...], "foreign_keys": [...]}``.
    """
    export_data: Dict[str, Dict[str, Any]] = {}

    for element in schema_elements:
        elem_type = (element.type or "").lower()
        meta = element.metadata or {}

        if elem_type in ("table", "view"):
            table_entry = export_data.setdefault(
                element.name,
                {"columns": [], "foreign_keys": []},
            )
            fks = meta.get("foreign_keys")
            if isinstance(fks, list):
                table_entry["foreign_keys"].extend(fks)
        elif elem_type == "column":
            table_name = meta.get("table")
            if not table_name and "." in element.name:
                table_name = element.name.split(".", 1)[0]
            if not table_name:
                continue

            table_entry = export_data.setdefault(
                table_name,
                {"columns": [], "foreign_keys": []},
            )

            col_name = element.name
            prefix = f"{table_name}."
            if col_name.startswith(prefix):
                col_name = col_name[len(prefix) :]

            col_type = str(meta.get("dtype") or "unknown")
            table_entry["columns"].append(
                {"name": col_name, "type": col_type}
            )

    return export_data


def export_schema(db_config: DatabaseConfig, output_file: str) -> bool:
    """
    Connect to the database, load the schema, and write it to a JSON file.

    Args:
        db_config: Database connection configuration.
        output_file: Destination path for the exported JSON schema.

    Returns:
        True if export succeeded, False otherwise.
    """
    print(f"Connecting to database ({db_config.type})...")
    pool = ConnectionPool(db_config)

    try:
        if not pool.get_adapter().validate_connection():
            print("Error: Could not connect to the database.")
            return False

        loader = SchemaLoader(pool)
        print("Loading schema...")
        schema_elements = loader.load_schema()

        export_data = build_schema_export(schema_elements)
        print(f"Found {len(export_data)} tables/views.")

        print(f"Writing to {output_file}...")
        with open(output_file, "w", encoding="utf-8") as file_handle:
            json.dump(export_data, file_handle, indent=2)

        print("Export complete.")
        return True

    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"An error occurred: {exc}")
        return False
    finally:
        pool.dispose()


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entrypoint for schema export."""
    load_dotenv()

    try:
        default_port = _parse_port(os.getenv("DB_PORT"), default=1433)
    except ValueError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    parser = argparse.ArgumentParser(
        description="Export database schema to JSON."
    )
    parser.add_argument(
        "--host",
        default=os.getenv("DB_HOST", "localhost"),
        help="Database host",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help="Database port",
    )
    parser.add_argument(
        "--database",
        default=os.getenv("DB_NAME", "MedicalDB"),
        help="Database name",
    )
    parser.add_argument(
        "--username",
        default=os.getenv("DB_USER", "sa"),
        help="Database username",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("DB_PASSWORD"),
        help="Database password",
    )
    parser.add_argument(
        "--type",
        default=os.getenv("DB_TYPE", "sqlserver"),
        help="Database type (sqlserver, sqlite)",
    )
    parser.add_argument(
        "--output",
        default="schema_export.json",
        help="Output JSON file path",
    )

    args = parser.parse_args(argv)

    is_sqlite = args.type.strip().lower() == "sqlite"
    if not is_sqlite and not args.password:
        print(
            "Error: Password is required via --password or DB_PASSWORD "
            "env var for non-sqlite databases."
        )
        sys.exit(1)

    db_config = DatabaseConfig(
        host=args.host,
        port=args.port,
        database=args.database,
        username=args.username or "",
        password=args.password or "",
        type=args.type,
    )

    if not export_schema(db_config, args.output):
        sys.exit(1)


if __name__ == "__main__":
    main()
