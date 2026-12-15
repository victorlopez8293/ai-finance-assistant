import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.database import (
    create_tables,
    get_available_months,
    get_dashboard_data,
    get_recent_transactions,
    get_transactions_by_category,
    save_transaction,
)


class DatabaseEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.db"
        self.database_patch = patch("app.database.DB_NAME", str(self.database_path))
        self.database_patch.start()

    def tearDown(self):
        self.database_patch.stop()
        self.temporary_directory.cleanup()

    def test_existing_transactions_migrate_to_sandbox_without_loss(self):
        connection = sqlite3.connect(self.database_path)
        connection.execute(
            """
            CREATE TABLE transactions (
                id TEXT PRIMARY KEY,
                merchant TEXT,
                amount REAL,
                transaction_date TEXT,
                category TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO transactions
                (id, merchant, amount, transaction_date, category)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("txn-1", "Sandbox shop", 12.5, "2026-12-01", "FOOD"),
        )
        connection.commit()
        connection.close()

        create_tables()

        connection = sqlite3.connect(self.database_path)
        row = connection.execute(
            """
            SELECT
                id,
                item_id,
                environment,
                merchant,
                amount,
                transaction_date,
                category
            FROM transactions
            """
        ).fetchone()
        columns = connection.execute("PRAGMA table_info(transactions)").fetchall()
        connection.close()

        self.assertEqual(
            row,
            (
                "txn-1",
                "legacy-unassigned",
                "sandbox",
                "Sandbox shop",
                12.5,
                "2026-12-01",
                "FOOD",
            ),
        )
        primary_key = [
            name
            for _, name in sorted(
                (column[5], column[1])
                for column in columns
                if column[5]
            )
        ]
        self.assertEqual(primary_key, ["environment", "item_id", "id"])

    def test_queries_and_transaction_ids_are_environment_scoped(self):
        create_tables()
        save_transaction(
            "shared-id",
            "Sandbox shop",
            12.5,
            "2026-12-01",
            "FOOD",
            environment="sandbox",
        )
        save_transaction(
            "shared-id",
            "Production shop",
            90.0,
            "2026-12-15",
            "TRAVEL",
            environment="production",
            item_id="production-item",
        )
        save_transaction(
            "shared-id",
            "Second Sandbox shop",
            20.0,
            "2026-12-02",
            "SHOPPING",
            environment="sandbox",
            item_id="another-sandbox-item",
        )

        self.assertEqual(
            get_dashboard_data(environment="sandbox"),
            [("FOOD", 12.5), ("SHOPPING", 20.0)],
        )
        self.assertEqual(
            get_dashboard_data(environment="production"),
            [("TRAVEL", 90.0)],
        )
        self.assertEqual(
            get_recent_transactions(environment="sandbox"),
            [
                ("Second Sandbox shop", 20.0, "2026-12-02"),
                ("Sandbox shop", 12.5, "2026-12-01"),
            ],
        )
        self.assertEqual(
            get_transactions_by_category(
                "TRAVEL",
                environment="production",
            ),
            [("Production shop", 90.0, "2026-12-15")],
        )
        self.assertEqual(
            get_available_months(environment="sandbox"),
            ["2026-12"],
        )


if __name__ == "__main__":
    unittest.main()
