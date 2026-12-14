"""
Setup healthyR Demo Script.

Loads healthyR .rda data into a SQLite database and ingests its schema
into the RAG vector store.
"""
import argparse
import contextlib
import os
import sqlite3
import sys
from typing import List, Optional

# Add project root to path when invoked as a standalone script
sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

from scripts.ingest_schema import ingest_schema
from src.database.models import DatabaseConfig
from src.rag.models import RAGConfig


def ingest_healthyr_data(db_path: str, rda_path: str) -> None:
    """
    Ingest healthyR data from an .rda file into a SQLite database.

    Args:
        db_path: Target SQLite database file path.
        rda_path: Path to the source .rda data file.

    Raises:
        FileNotFoundError: If ``rda_path`` does not exist.
        ValueError: If the .rda file contains no datasets.
    """
    print(f"Loading data from {rda_path}...")
    if not os.path.exists(rda_path):
        raise FileNotFoundError(f"RDA file not found: {rda_path}")

    import rdata  # pylint: disable=import-outside-toplevel

    parsed = rdata.parser.parse_file(rda_path)
    converted = rdata.conversion.convert(parsed)

    if not converted:
        raise ValueError(f"No datasets found in RDA file: {rda_path}")

    df_name = list(converted.keys())[0]
    df = converted[df_name]

    print(f"Found dataframe '{df_name}' with shape {df.shape}")

    # Clean up column names (replace . with _)
    df.columns = [c.replace(".", "_") for c in df.columns]

    # SQLite stores booleans as 0/1 integers
    for col in df.select_dtypes(include=["bool"]).columns:
        df[col] = df[col].fillna(False).astype(int)

    print(f"Connecting to database {db_path}...")
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        with conn:
            print(f"Writing table '{df_name}'...")
            df.to_sql(df_name, conn, if_exists="replace", index=False)

    print("Data ingestion complete.")


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entrypoint for setting up the healthyR SQLite demo environment."""
    parser = argparse.ArgumentParser(
        description="Setup demo environment with healthyR data."
    )
    parser.add_argument(
        "--db-name",
        default="demo.db",
        help="SQLite database filename",
    )
    parser.add_argument(
        "--rda-path",
        default="data/healthyR_data.rda",
        help="Path to .rda file",
    )
    parser.add_argument(
        "--persist-dir",
        default="./data/vector_db_demo",
        help="Vector store persistence directory",
    )

    args = parser.parse_args(argv)

    if not os.path.exists(args.rda_path):
        print(f"Error: RDA file not found: {args.rda_path}")
        sys.exit(1)

    try:
        ingest_healthyr_data(args.db_name, args.rda_path)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"Error: Failed to ingest healthyR data: {exc}")
        sys.exit(1)

    print("\nIngesting schema into RAG system...")
    db_config = DatabaseConfig(
        host="localhost",
        port=0,
        database=args.db_name,
        username="",
        password="",
        type="sqlite",
    )
    rag_config = RAGConfig(persist_directory=args.persist_dir)

    if not ingest_schema(db_config, rag_config):
        print("Error: Schema ingestion failed.")
        sys.exit(1)

    print("\nSetup complete!")
    print("To run the demo, set the following environment variables:")
    print("  DB_TYPE=sqlite")
    print(f"  DB_NAME={args.db_name}")
    print(f"  RAG_PERSIST_DIRECTORY={args.persist_dir}")
    print("Then run: python src/main.py")


if __name__ == "__main__":
    main()
