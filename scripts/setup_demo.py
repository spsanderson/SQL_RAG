"""
Setup Demo Script.

Creates a sample SQLite demo database and ingests its schema into the
RAG vector store.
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


def create_sample_data(db_path: str) -> None:
    """Create sample tables and rows in a SQLite database."""
    print(f"Creating sample data in {db_path}...")

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        with conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS Patients (
                    PatientID INTEGER PRIMARY KEY,
                    FirstName TEXT NOT NULL,
                    LastName TEXT NOT NULL,
                    DateOfBirth DATE,
                    Gender TEXT,
                    Email TEXT
                )
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS Visits (
                    VisitID INTEGER PRIMARY KEY,
                    PatientID INTEGER,
                    VisitDate DATETIME,
                    Reason TEXT,
                    Diagnosis TEXT,
                    FOREIGN KEY (PatientID) REFERENCES Patients(PatientID)
                )
                """
            )

            patients = [
                (1, "John", "Doe", "1980-01-01", "M", "john.doe@example.com"),
                (2, "Jane", "Smith", "1990-05-15", "F", "jane.smith@example.com"),
                (
                    3,
                    "Bob",
                    "Johnson",
                    "1975-11-20",
                    "M",
                    "bob.johnson@example.com",
                ),
            ]
            cursor.executemany(
                "INSERT OR IGNORE INTO Patients VALUES (?, ?, ?, ?, ?, ?)",
                patients,
            )

            visits = [
                (1, 1, "2023-01-10 09:00:00", "Checkup", "Healthy"),
                (2, 1, "2023-06-15 14:30:00", "Fever", "Flu"),
                (3, 2, "2023-02-20 10:15:00", "Back pain", "Muscle strain"),
                (4, 3, "2023-03-05 11:00:00", "Headache", "Migraine"),
            ]
            cursor.executemany(
                "INSERT OR IGNORE INTO Visits VALUES (?, ?, ?, ?, ?)",
                visits,
            )

    print("Sample data created successfully.")


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entrypoint for setting up the SQLite demo environment."""
    parser = argparse.ArgumentParser(
        description="Setup demo environment with SQLite."
    )
    parser.add_argument(
        "--db-name",
        default="demo.db",
        help="SQLite database filename",
    )
    parser.add_argument(
        "--persist-dir",
        default="./data/vector_db_demo",
        help="Vector store persistence directory",
    )

    args = parser.parse_args(argv)

    create_sample_data(args.db_name)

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

    print("\nDemo setup complete!")
    print("To run the demo, set the following environment variables:")
    print("  DB_TYPE=sqlite")
    print(f"  DB_NAME={args.db_name}")
    print(f"  RAG_PERSIST_DIRECTORY={args.persist_dir}")
    print("Then run: python src/main.py")


if __name__ == "__main__":
    main()
