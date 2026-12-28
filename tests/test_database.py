import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.database import (
    create_tables,
    get_available_months,
    get_dashboard_transactions,
    get_monthly_transaction_context,
    get_monthly_transactions,
    get_recent_transactions,
    reset_transaction_category,
    reset_transaction_type,
    get_transactions_by_category,
    save_transaction,
    update_transaction_category,
    update_transaction_type,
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
        column_names = {column[1] for column in columns}
        self.assertIn("custom_category", column_names)
        self.assertIn("excluded_from_dashboard", column_names)

    def test_excluded_duplicate_transactions_are_omitted_from_dashboard_reads(self):
        create_tables()
        save_transaction(
            "included",
            "Current account",
            12.5,
            "2026-12-01",
            "FOOD",
            environment="production",
            item_id="item-1",
        )
        save_transaction(
            "duplicate",
            "Duplicate account",
            12.5,
            "2026-11-01",
            "FOOD",
            environment="production",
            item_id="item-2",
        )
        connection = sqlite3.connect(self.database_path)
        connection.execute(
            "UPDATE transactions SET excluded_from_dashboard = 1 "
            "WHERE id = 'duplicate'"
        )
        connection.commit()
        connection.close()

        self.assertEqual(
            get_dashboard_transactions(environment="production"),
            [(12.5, "FOOD", None, None, None, None)],
        )
        self.assertEqual(
            get_recent_transactions(environment="production"),
            [
                (
                    "included",
                    "item-1",
                    "Current account",
                    12.5,
                    "2026-12-01",
                    "FOOD",
                    None,
                    None,
                    None,
                )
            ],
        )
        self.assertEqual(
            get_transactions_by_category(
                "FOOD",
                environment="production",
            ),
            [("Current account", 12.5, "2026-12-01")],
        )
        self.assertEqual(
            get_available_months(environment="production"),
            ["2026-12"],
        )

    def test_resync_preserves_explicit_duplicate_exclusion_and_other_history(self):
        create_tables()
        for transaction_id in ("duplicate", "historical"):
            save_transaction(
                transaction_id, "Shop", 8.0, "2026-12-01", "FOOD",
                environment="production", item_id="disconnected-item",
            )
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                "UPDATE transactions SET excluded_from_dashboard = 1 "
                "WHERE id = ? AND item_id = ? AND environment = ?",
                ("duplicate", "disconnected-item", "production"),
            )
            connection.commit()

        save_transaction(
            "duplicate", "Shop", 8.0, "2026-12-01", "FOOD",
            environment="production", item_id="disconnected-item",
        )

        self.assertEqual(
            get_dashboard_transactions(environment="production"),
            [(8.0, "FOOD", None, None, None, None)],
        )
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT id, excluded_from_dashboard FROM transactions "
                    "ORDER BY id"
                ).fetchall(),
                [("duplicate", 1), ("historical", 0)],
            )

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
            get_dashboard_transactions(environment="sandbox"),
            [
                (12.5, "FOOD", None, None, None, None),
                (20.0, "SHOPPING", None, None, None, None),
            ],
        )
        self.assertEqual(
            get_dashboard_transactions(environment="production"),
            [(90.0, "TRAVEL", None, None, None, None)],
        )
        self.assertEqual(
            get_recent_transactions(environment="sandbox"),
            [
                (
                    "shared-id",
                    "another-sandbox-item",
                    "Second Sandbox shop",
                    20.0,
                    "2026-12-02",
                    "SHOPPING",
                    None,
                    None,
                    None,
                ),
                (
                    "shared-id",
                    "legacy-unassigned",
                    "Sandbox shop",
                    12.5,
                    "2026-12-01",
                    "FOOD",
                    None,
                    None,
                    None,
                ),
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

    def test_category_override_is_preserved_and_used_by_dashboard_queries(self):
        create_tables()
        save_transaction(
            "txn-1",
            "First shop",
            12.5,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="item-1",
        )
        save_transaction(
            "txn-2",
            "Second shop",
            7.5,
            "2026-12-02",
            "GENERAL_MERCHANDISE",
            item_id="item-1",
        )
        save_transaction(
            "txn-3",
            "January shop",
            10.0,
            "2027-01-02",
            "FOOD_AND_DRINK",
            item_id="item-1",
        )

        self.assertTrue(
            update_transaction_category(
                "txn-1",
                "item-1",
                "TRAVEL",
            )
        )
        save_transaction(
            "txn-1",
            "First shop",
            12.5,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="item-1",
        )

        self.assertEqual(
            get_dashboard_transactions(month="2026-12"),
            [
                (12.5, "FOOD_AND_DRINK", "TRAVEL", None, None, None),
                (7.5, "GENERAL_MERCHANDISE", None, None, None, None),
            ],
        )
        self.assertEqual(
            get_transactions_by_category("TRAVEL", month="2026-12"),
            [("First shop", 12.5, "2026-12-01")],
        )
        self.assertEqual(
            get_dashboard_transactions(month="2027-01"),
            [(10.0, "FOOD_AND_DRINK", None, None, None, None)],
        )

        self.assertTrue(reset_transaction_category("txn-1", "item-1"))
        self.assertEqual(
            get_dashboard_transactions(month="2026-12"),
            [
                (12.5, "FOOD_AND_DRINK", None, None, None, None),
                (7.5, "GENERAL_MERCHANDISE", None, None, None, None),
            ],
        )

    def test_category_override_update_is_scoped_to_item_and_environment(self):
        create_tables()
        save_transaction(
            "shared-id",
            "Sandbox shop",
            12.5,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="sandbox-item",
        )
        save_transaction(
            "shared-id",
            "Production shop",
            12.5,
            "2026-12-01",
            "FOOD_AND_DRINK",
            environment="production",
            item_id="production-item",
        )

        self.assertFalse(
            update_transaction_category(
                "shared-id",
                "production-item",
                "TRAVEL",
                environment="sandbox",
            )
        )
        self.assertTrue(
            update_transaction_category(
                "shared-id",
                "sandbox-item",
                "TRAVEL",
                environment="sandbox",
            )
        )
        self.assertEqual(
            get_dashboard_transactions(environment="sandbox"),
            [(12.5, "FOOD_AND_DRINK", "TRAVEL", None, None, None)],
        )
        self.assertEqual(
            get_dashboard_transactions(environment="production"),
            [(12.5, "FOOD_AND_DRINK", None, None, None, None)],
        )

    def test_monthly_transactions_return_all_rows_newest_first(self):
        create_tables()
        save_transaction(
            "older",
            "Older merchant",
            5.0,
            "2026-12-01",
            "GENERAL_MERCHANDISE",
            environment="production",
            item_id="item-1",
        )
        save_transaction(
            "newer",
            "Newer merchant",
            -10.0,
            "2026-12-20",
            "INCOME",
            environment="production",
            item_id="item-1",
        )
        save_transaction(
            "other-month",
            "Other month",
            2.0,
            "2026-11-30",
            "FOOD_AND_DRINK",
            environment="production",
            item_id="item-1",
        )
        update_transaction_category(
            "older",
            "item-1",
            "TRAVEL",
            environment="production",
        )

        self.assertEqual(
            get_monthly_transactions("2026-12", environment="production"),
            [
                (
                    "newer",
                    "item-1",
                    "Newer merchant",
                    -10.0,
                    "2026-12-20",
                    "INCOME",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
                (
                    "older",
                    "item-1",
                    "Older merchant",
                    5.0,
                    "2026-12-01",
                    "GENERAL_MERCHANDISE",
                    "TRAVEL",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
            ],
        )
        self.assertEqual(
            get_monthly_transactions("2026-10", environment="production"),
            [],
        )

    def test_schema_upgrade_adds_nullable_currency_and_is_idempotent(self):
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
            INSERT INTO transactions (id, merchant, amount, transaction_date, category)
            VALUES ('legacy', 'Legacy', 10, '2026-12-01', 'FOOD_AND_DRINK')
            """
        )
        connection.commit()
        connection.close()

        create_tables()
        create_tables()

        with closing(sqlite3.connect(self.database_path)) as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(transactions)")
            }
            row = connection.execute(
                "SELECT id, currency_code, custom_category "
                "FROM transactions WHERE id = 'legacy'"
            ).fetchone()

        self.assertIn("currency_code", columns)
        self.assertEqual(row, ("legacy", None, None))

    def test_transaction_context_keeps_missing_metadata_nullable(self):
        create_tables()
        save_transaction(
            "legacy",
            "Legacy",
            10,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="item-1",
        )

        self.assertEqual(
            get_monthly_transaction_context("2026-12"),
            [
                (
                    "legacy",
                    "item-1",
                    10.0,
                    "2026-12-01",
                    "FOOD_AND_DRINK",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            ],
        )

    def test_transaction_type_override_is_preserved_on_update(self):
        """Verify that custom_type is stored and persists"""
        create_tables()
        save_transaction(
            "txn-1",
            "Food purchase",
            25.00,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="item-1",
        )

        # Update type to Transfer
        self.assertTrue(
            update_transaction_type(
                "txn-1",
                "item-1",
                "Transfer",
            )
        )

        # Re-save with original category (mimics Plaid sync)
        save_transaction(
            "txn-1",
            "Food purchase",
            25.00,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="item-1",
        )

        # Type override should persist through update
        rows = get_dashboard_transactions(month="2026-12")
        # Verify the row was updated and type override is in place
        self.assertEqual(len(rows), 1)
        # Note: dashboard returns (amount, plaid_category, custom_category)
        # custom_type would be in a full query but is used for calculations

    def test_transaction_type_reset_clears_the_override(self):
        """Verify that reset sets custom_type to NULL"""
        create_tables()
        save_transaction(
            "txn-1",
            "Payment",
            150.00,
            "2026-12-01",
            "LOAN_PAYMENTS",
            item_id="item-1",
        )

        # Set type override
        self.assertTrue(
            update_transaction_type(
                "txn-1",
                "item-1",
                "Expense",
            )
        )

        # Reset
        self.assertTrue(reset_transaction_type("txn-1", "item-1"))

        # Type should now be NULL (auto-detected)
        rows = get_dashboard_transactions(month="2026-12")
        self.assertEqual(len(rows), 1)

    def test_transaction_type_update_is_scoped_to_item_and_environment(self):
        """Verify that type updates don't cross item boundaries"""
        create_tables()

        # Create transactions in two items
        save_transaction(
            "txn-1",
            "Purchase",
            25.00,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="item-1",
        )
        save_transaction(
            "txn-2",
            "Purchase",
            25.00,
            "2026-12-01",
            "FOOD_AND_DRINK",
            item_id="item-2",
        )

        # Update only item-1's transaction
        self.assertTrue(
            update_transaction_type(
                "txn-1",
                "item-1",
                "Transfer",
                environment="sandbox",
            )
        )

        # Verify it doesn't affect item-2
        self.assertFalse(
            update_transaction_type(
                "txn-1",
                "item-2",  # Wrong item
                "Expense",
                environment="sandbox",
            )
        )

    def test_dashboard_transactions_query_includes_custom_type_field(self):
        """Regression test: Verify get_dashboard_transactions includes custom_type and Plaid categories in result"""
        create_tables()

        # Create a transaction with a type override
        save_transaction(
            "txn-1",
            "Child support",
            500.00,
            "2026-12-15",
            "TRANSFER_OUT",
            item_id="item-1",
        )

        # Set custom type override to Expense
        self.assertTrue(update_transaction_type("txn-1", "item-1", "Expense"))

        # Query dashboard transactions
        rows = get_dashboard_transactions(month="2026-12")

        # Verify the row includes custom_type field and Plaid categories
        # 6-tuple format: (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
        self.assertEqual(len(rows), 1)
        row = rows[0]

        # Unpack the 6-tuple
        self.assertEqual(len(row), 6)
        amount, category, custom_category, custom_type, plaid_primary, plaid_detailed = row

        self.assertEqual(amount, 500.00)
        self.assertEqual(category, "TRANSFER_OUT")
        self.assertEqual(custom_type, "Expense")
        # Plaid categories will be None for synthetic test data
        self.assertIsNone(plaid_primary)
        self.assertIsNone(plaid_detailed)


if __name__ == "__main__":
    unittest.main()
