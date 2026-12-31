import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.main as main
from app.auth import AuthenticatedUser
from app.dashboard_repository import (
    DashboardReadError,
    build_transaction_classification_preview,
    get_available_months,
    get_dashboard_data,
    get_monthly_transaction_context,
    get_monthly_transactions,
    get_recent_transactions,
    get_supabase_available_months,
    get_supabase_dashboard_data,
    get_supabase_monthly_transactions,
    get_supabase_transactions_by_category,
    get_transactions_by_category,
)
from app.supabase_client import (
    SupabaseNotConfiguredError,
    SupabaseReadError,
    get_supabase_recent_transactions,
    reset_supabase_transaction_category,
    update_supabase_transaction_category,
)


USER_ID = "00000000-0000-0000-0000-000000000001"
USER = AuthenticatedUser(USER_ID, "verified-access-token")


class RecentTransactionsQuery:
    def __init__(self, rows=None, error=None):
        self.rows = [] if rows is None else rows
        self.error = error
        self.selected_fields = None
        self.filters = []
        self.ordering = None
        self.row_limit = None
        self.date_filters = []
        self.range_calls = []
        self.update_payload = None

    def select(self, fields):
        self.selected_fields = fields
        return self

    def update(self, payload):
        self.update_payload = payload
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def gte(self, field, value):
        self.date_filters.append(("gte", field, value))
        return self

    def lt(self, field, value):
        self.date_filters.append(("lt", field, value))
        return self

    def order(self, field, desc=False):
        if self.ordering is None:
            self.ordering = []
        self.ordering.append((field, desc))
        return self

    def limit(self, value):
        self.row_limit = value
        return self

    def range(self, start, end):
        self.range_calls.append((start, end))
        return self

    def execute(self):
        if self.error:
            raise self.error
        if self.range_calls:
            start, end = self.range_calls[-1]
            return SimpleNamespace(data=self.rows[start:end + 1])
        if self.row_limit is not None:
            return SimpleNamespace(data=self.rows[:self.row_limit])
        return SimpleNamespace(data=self.rows)


class RecentTransactionsClient:
    def __init__(self, query):
        self.query = query
        self.table_name = None

    def table(self, name):
        self.table_name = name
        return self.query


class DashboardRepositoryTests(unittest.TestCase):
    def test_dashboard_keeps_disconnected_history_but_excludes_flagged_duplicates(self):
        class FilteringQuery(RecentTransactionsQuery):
            def execute(self):
                rows = self.rows
                for field, value in self.filters:
                    if field == "plaid_items.environment":
                        rows = [
                            row for row in rows
                            if row["plaid_items"]["environment"] == value
                        ]
                    else:
                        rows = [row for row in rows if row.get(field) == value]
                start, end = self.range_calls[-1]
                return SimpleNamespace(data=rows[start:end + 1])

        query = FilteringQuery(rows=[
            {
                "user_id": USER_ID,
                "plaid_items": {"environment": "production", "status": "disconnected"},
                "excluded_from_dashboard": False,
                "category": "FOOD",
                "amount": Decimal("8.00"),
            },
            {
                "user_id": USER_ID,
                "plaid_items": {"environment": "production", "status": "disconnected"},
                "excluded_from_dashboard": True,
                "category": "FOOD",
                "amount": Decimal("8.00"),
            },
        ])
        with patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV", "production",
        ), patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=RecentTransactionsClient(query),
        ):
            result = get_supabase_dashboard_data(USER_ID, USER.access_token)

        self.assertEqual(result["expenses"], 8.0)
        self.assertNotIn(("plaid_items.status", "active"), query.filters)

    def test_supabase_read_is_scoped_ordered_and_limited(self):
        query = RecentTransactionsQuery(
            rows=[
                {
                    "plaid_transaction_id": "plaid-txn-1",
                    "item_id": "item-1",
                    "merchant": "Market",
                    "amount": Decimal("12.34"),
                    "transaction_date": "2026-12-10",
                    "category": "FOOD_AND_DRINK",
                    "custom_category": "TRAVEL",
                    "plaid_primary_category": "FOOD_AND_DRINK",
                    "plaid_detailed_category": "FOOD_AND_DRINK_FAST_FOOD",
                }
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.supabase_client.DASHBOARD_PLAID_ENV",
            "production",
        ), patch(
            "app.supabase_client.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_recent_transactions(
                USER_ID,
                USER.access_token,
            )

        self.assertEqual(client.table_name, "transactions")
        self.assertEqual(
            query.selected_fields,
            "plaid_transaction_id,item_id,merchant,amount,"
            "transaction_date,category,custom_category,"
            "plaid_primary_category,plaid_detailed_category,"
            "plaid_items!transactions_item_owner_fk!inner(environment)",
        )
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("plaid_items.environment", "production"),
                ("excluded_from_dashboard", False),
            ],
        )
        self.assertEqual(query.ordering, [("transaction_date", True)])
        self.assertEqual(query.row_limit, 10)
        self.assertEqual(
            result,
            [
                (
                    "plaid-txn-1",
                    "item-1",
                    "Market",
                    12.34,
                    "2026-12-10",
                    "FOOD_AND_DRINK",
                    "TRAVEL",
                    "FOOD_AND_DRINK",
                    "FOOD_AND_DRINK_FAST_FOOD",
                )
            ],
        )

    def test_repository_returns_supabase_rows_without_sqlite_fallback(self):
        supabase_rows = [("Supabase merchant", 8.25, "2026-12-11")]
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "supabase",
        ), patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            return_value=supabase_rows,
        ), patch(
            "app.dashboard_repository.get_sqlite_recent_transactions"
        ) as sqlite_read:
            result = get_recent_transactions(USER)

        self.assertEqual(result, supabase_rows)
        sqlite_read.assert_not_called()

    def test_repository_does_not_fall_back_on_supabase_read_error(self):
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "supabase",
        ), patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            side_effect=SupabaseReadError("Supabase read failed."),
        ), patch(
            "app.dashboard_repository.get_sqlite_recent_transactions",
        ) as sqlite_read:
            with self.assertLogs("app.dashboard_repository", level="ERROR"):
                with self.assertRaises(DashboardReadError):
                    get_recent_transactions(USER)

        sqlite_read.assert_not_called()

    def test_repository_reports_when_supabase_is_not_configured(self):
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "supabase",
        ), patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            side_effect=SupabaseNotConfiguredError("Not configured."),
        ), patch(
            "app.dashboard_repository.get_sqlite_recent_transactions",
        ) as sqlite_read:
            with self.assertLogs("app.dashboard_repository", level="ERROR"):
                with self.assertRaises(DashboardReadError):
                    get_recent_transactions(USER)

        sqlite_read.assert_not_called()

    def test_repository_does_not_fallback_for_empty_supabase_result(self):
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "supabase",
        ), patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            return_value=[],
        ), patch(
            "app.dashboard_repository.get_sqlite_recent_transactions"
        ) as sqlite_read:
            self.assertEqual(get_recent_transactions(USER), [])

        sqlite_read.assert_not_called()

    def test_repository_uses_sqlite_only_when_rollback_is_selected(self):
        sqlite_rows = [("SQLite merchant", 5.5, "2026-12-09")]
        with patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV", "sandbox"
        ), patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "sqlite",
        ), patch(
            "app.dashboard_repository.get_sqlite_recent_transactions",
            return_value=sqlite_rows,
        ) as sqlite_read, patch(
            "app.dashboard_repository.get_supabase_recent_transactions"
        ) as supabase_read:
            result = get_recent_transactions(USER)

        self.assertEqual(result, sqlite_rows)
        sqlite_read.assert_called_once_with(environment="sandbox")
        supabase_read.assert_not_called()

    def test_explicit_rollback_uses_sqlite_for_every_dashboard_read(self):
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "sqlite",
        ), patch(
            "app.dashboard_repository._get_sqlite_dashboard_data",
            return_value={
                "income": 0.0,
                "expenses": 2.0,
                "refunds": 0.0,
                "net_cash_flow": -2.0,
                "categories": [
                    {
                        "category": "FOOD",
                        "income": 0.0,
                        "expenses": 2.0,
                        "refunds": 0.0,
                        "net": 2.0,
                        "net_cash_flow": -2.0,
                    }
                ],
            },
        ), patch(
            "app.dashboard_repository.get_sqlite_recent_transactions",
            return_value=[("Market", 2.0, "2026-12-01")],
        ), patch(
            "app.dashboard_repository.get_sqlite_transactions_by_category",
            return_value=[("Market", 2.0, "2026-12-01")],
        ), patch(
            "app.dashboard_repository.get_sqlite_available_months",
            return_value=["2026-12"],
        ), patch(
            "app.dashboard_repository.get_supabase_dashboard_data"
        ) as supabase_dashboard, patch(
            "app.dashboard_repository.get_supabase_recent_transactions"
        ) as supabase_recent, patch(
            "app.dashboard_repository.get_supabase_transactions_by_category"
        ) as supabase_category, patch(
            "app.dashboard_repository.get_supabase_available_months"
        ) as supabase_months:
            self.assertEqual(
                get_dashboard_data(USER, "2026-12"),
                {
                    "income": 0.0,
                    "expenses": 2.0,
                    "refunds": 0.0,
                    "net_cash_flow": -2.0,
                    "categories": [
                        {
                            "category": "FOOD",
                            "income": 0.0,
                            "expenses": 2.0,
                            "refunds": 0.0,
                            "net": 2.0,
                            "net_cash_flow": -2.0,
                        }
                    ],
                },
            )
            self.assertEqual(
                get_recent_transactions(USER),
                [("Market", 2.0, "2026-12-01")],
            )
            self.assertEqual(
                get_transactions_by_category(USER, "FOOD", "2026-12"),
                [("Market", 2.0, "2026-12-01")],
            )
            self.assertEqual(get_available_months(USER), ["2026-12"])

        supabase_dashboard.assert_not_called()
        supabase_recent.assert_not_called()
        supabase_category.assert_not_called()
        supabase_months.assert_not_called()

    def test_dashboard_totals_are_aggregated_and_month_scoped(self):
        query = RecentTransactionsQuery(
            rows=[
                {"category": "FOOD", "amount": Decimal("12.34")},
                {"category": "FOOD", "amount": Decimal("7.66")},
                {"category": "TRAVEL", "amount": Decimal("5.00")},
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV", "sandbox"
        ), patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        self.assertEqual(
            result,
            {
                "income": 0.0,
                "expenses": 25.0,
                "refunds": 0.0,
                "net_cash_flow": -25.0,
                "categories": [
                    {
                        "category": "FOOD",
                        "income": 0.0,
                        "expenses": 20.0,
                        "refunds": 0.0,
                        "net": 20.0,
                        "net_cash_flow": -20.0,
                    },
                    {
                        "category": "Travel",
                        "income": 0.0,
                        "expenses": 5.0,
                        "refunds": 0.0,
                        "net": 5.0,
                        "net_cash_flow": -5.0,
                    },
                ],
            },
        )
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("plaid_items.environment", "sandbox"),
                ("excluded_from_dashboard", False),
            ],
        )
        self.assertEqual(
            query.date_filters,
            [
                ("gte", "transaction_date", "2026-12-01"),
                ("lt", "transaction_date", "2027-01-01"),
            ],
        )

    def test_cash_flow_separates_income_refunds_and_excludes_transfers(self):
        query = RecentTransactionsQuery(
            rows=[
                {
                    "category": "INCOME",
                    "custom_category": None,
                    "amount": Decimal("-250.00"),
                },
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "amount": Decimal("20.00"),
                },
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "amount": Decimal("-5.00"),
                },
                {
                    "category": "TRANSFER_OUT",
                    "custom_category": None,
                    "amount": Decimal("100.00"),
                },
                {
                    "category": "TRANSFER_IN",
                    "custom_category": None,
                    "amount": Decimal("-100.00"),
                },
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        self.assertEqual(
            result,
            {
                "income": 250.0,
                "expenses": 20.0,
                "refunds": 5.0,
                "net_cash_flow": 235.0,
                "categories": [
                    {
                        "category": "Food & Drink",
                        "income": 0.0,
                        "expenses": 20.0,
                        "refunds": 5.0,
                        "net": 15.0,
                        "net_cash_flow": -15.0,
                    },
                    {
                        "category": "Income",
                        "income": 250.0,
                        "expenses": 0.0,
                        "refunds": 0.0,
                        "net": 0.0,
                        "net_cash_flow": 250.0,
                    }
                ],
            },
        )

    def test_sqlite_dashboard_uses_same_signed_cash_flow_rules(self):
        rows = [
            (-250.0, "INCOME", None),
            (20.0, "FOOD_AND_DRINK", None, None),
            (-5.0, "FOOD_AND_DRINK", None),
            (100.0, "TRANSFER_OUT", None, None),
            (-100.0, "TRANSFER_IN", None),
        ]
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "sqlite",
        ), patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV",
            "sandbox",
        ), patch(
            "app.dashboard_repository.get_sqlite_dashboard_transactions",
            return_value=rows,
        ) as sqlite_read, patch(
            "app.dashboard_repository.get_supabase_dashboard_data"
        ) as supabase_read:
            result = get_dashboard_data(USER, "2026-12")

        self.assertEqual(
            result,
            {
                "income": 250.0,
                "expenses": 20.0,
                "refunds": 5.0,
                "net_cash_flow": 235.0,
                "categories": [
                    {
                        "category": "Food & Drink",
                        "income": 0.0,
                        "expenses": 20.0,
                        "refunds": 5.0,
                        "net": 15.0,
                        "net_cash_flow": -15.0,
                    },
                    {
                        "category": "Income",
                        "income": 250.0,
                        "expenses": 0.0,
                        "refunds": 0.0,
                        "net": 0.0,
                        "net_cash_flow": 250.0,
                    }
                ],
            },
        )
        sqlite_read.assert_called_once_with(
            month="2026-12",
            environment="sandbox",
        )
        supabase_read.assert_not_called()

    def test_invalid_month_returns_empty_supabase_totals(self):
        query = RecentTransactionsQuery()
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-13",
            )

        self.assertEqual(
            result,
            {
                "income": 0.0,
                "expenses": 0.0,
                "refunds": 0.0,
                "net_cash_flow": 0.0,
                "categories": [],
            },
        )
        self.assertEqual(query.range_calls, [])

    def test_category_transactions_filter_and_order_rows(self):
        query = RecentTransactionsQuery(
            rows=[
                {
                    "merchant": "Market",
                    "amount": Decimal("12.34"),
                    "transaction_date": "2026-12-10",
                    "category": "FOOD",
                    "custom_category": None,
                }
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV", "sandbox"
        ), patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_transactions_by_category(
                USER_ID,
                USER.access_token,
                "FOOD",
                "2026-12",
            )

        self.assertEqual(result, [("Market", 12.34, "2026-12-10")])
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("plaid_items.environment", "sandbox"),
                ("excluded_from_dashboard", False),
            ],
        )
        self.assertEqual(
            query.ordering,
            [("transaction_date", True), ("id", False)],
        )

    def test_supabase_dashboard_and_category_reads_apply_overrides(self):
        query = RecentTransactionsQuery(
            rows=[
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": "TRAVEL",
                    "amount": Decimal("12.34"),
                    "merchant": "Airline",
                    "transaction_date": "2026-12-10",
                },
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "amount": Decimal("7.66"),
                    "merchant": "Market",
                    "transaction_date": "2026-12-09",
                },
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            dashboard = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )
            travel_transactions = get_supabase_transactions_by_category(
                USER_ID,
                USER.access_token,
                "TRAVEL",
                "2026-12",
            )

        self.assertEqual(
            dashboard,
            {
                "income": 0.0,
                "expenses": 20.0,
                "refunds": 0.0,
                "net_cash_flow": -20.0,
                "categories": [
                    {
                        "category": "Food & Drink",
                        "income": 0.0,
                        "expenses": 7.66,
                        "refunds": 0.0,
                        "net": 7.66,
                        "net_cash_flow": -7.66,
                    },
                    {
                        "category": "Travel",
                        "income": 0.0,
                        "expenses": 12.34,
                        "refunds": 0.0,
                        "net": 12.34,
                        "net_cash_flow": -12.34,
                    },
                ],
            },
        )
        self.assertEqual(
            travel_transactions,
            [("Airline", 12.34, "2026-12-10")],
        )

    def test_supabase_category_update_is_user_and_item_scoped(self):
        query = RecentTransactionsQuery(rows=[{"id": "transaction-row-id"}])
        client = RecentTransactionsClient(query)

        with patch(
            "app.supabase_client.get_supabase_user_client",
            return_value=client,
        ):
            updated = update_supabase_transaction_category(
                USER_ID,
                USER.access_token,
                "plaid-txn-1",
                "item-1",
                "TRAVEL",
            )

        self.assertTrue(updated)
        self.assertEqual(query.update_payload, {"custom_category": "TRAVEL"})
        self.assertEqual(query.selected_fields, "id")
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("item_id", "item-1"),
                ("plaid_transaction_id", "plaid-txn-1"),
            ],
        )

    def test_supabase_category_reset_clears_only_the_override(self):
        query = RecentTransactionsQuery(rows=[{"id": "transaction-row-id"}])
        client = RecentTransactionsClient(query)

        with patch(
            "app.supabase_client.get_supabase_user_client",
            return_value=client,
        ):
            reset = reset_supabase_transaction_category(
                USER_ID,
                USER.access_token,
                "plaid-txn-1",
                "item-1",
            )

        self.assertTrue(reset)
        self.assertEqual(query.update_payload, {"custom_category": None})
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("item_id", "item-1"),
                ("plaid_transaction_id", "plaid-txn-1"),
            ],
        )

    def test_available_months_are_distinct_and_descending(self):
        query = RecentTransactionsQuery(
            rows=[
                {"transaction_date": "2026-10-12"},
                {"transaction_date": "2026-12-01"},
                {"transaction_date": "2026-10-04"},
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_available_months(
                USER_ID,
                USER.access_token,
            )

        self.assertEqual(result, ["2026-12", "2026-10"])

    def test_monthly_transactions_include_account_and_override_and_paginate(self):
        rows = [
            {
                "plaid_transaction_id": f"transaction-{index}",
                "item_id": "item-1",
                "merchant": "Market",
                "amount": Decimal("12.34"),
                "transaction_date": "2026-12-10",
                "category": "FOOD_AND_DRINK",
                "custom_category": "TRAVEL",
                "plaid_primary_category": "FOOD_AND_DRINK",
                "plaid_detailed_category": "FOOD_AND_DRINK_FAST_FOOD",
                "pending": False,
                "accounts": {
                    "plaid_account_id": "account-1",
                    "name": "Checking",
                    "official_name": "Everyday Checking",
                    "mask": "1234",
                    "type": "depository",
                    "subtype": "checking",
                },
            }
            for index in range(1001)
        ]
        query = RecentTransactionsQuery(rows=rows)
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_monthly_transactions(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        self.assertEqual(len(result), 1001)
        self.assertEqual(
            result[0],
            {
                "id": "transaction-0",
                "item_id": "item-1",
                "merchant": "Market",
                "amount": 12.34,
                "date": "2026-12-10",
                "plaid_category": "FOOD_AND_DRINK",
                "custom_category": "TRAVEL",
                "category": "TRAVEL",
                "plaid_primary_category": "FOOD_AND_DRINK",
                "plaid_detailed_category": "FOOD_AND_DRINK_FAST_FOOD",
                "custom_type": None,
                "account_id": "account-1",
                "account_name": "Everyday Checking",
                "account_mask": "1234",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
        )
        self.assertEqual(
            query.date_filters,
            [
                ("gte", "transaction_date", "2026-12-01"),
                ("lt", "transaction_date", "2027-01-01"),
            ],
        )
        self.assertEqual(
            query.ordering,
            [("transaction_date", True), ("id", False)],
        )
        self.assertEqual(query.range_calls, [(0, 999), (1000, 1999)])

    def test_monthly_transactions_empty_month_returns_empty_list(self):
        query = RecentTransactionsQuery()
        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=RecentTransactionsClient(query),
        ):
            self.assertEqual(
                get_supabase_monthly_transactions(
                    USER_ID,
                    USER.access_token,
                    "2026-11",
                ),
                [],
            )

    def test_monthly_transactions_use_selected_data_source(self):
        rows = [
            (
                "transaction-1",
                "item-1",
                "Market",
                12.34,
                "2026-12-10",
                "FOOD_AND_DRINK",
                "TRAVEL",
                "FOOD_AND_DRINK",
                "FOOD_AND_DRINK_FAST_FOOD",
                None,
                "account-1",
                0,
                None,
                None,
            )
        ]
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "sqlite",
        ), patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV",
            "sandbox",
        ), patch(
            "app.dashboard_repository.get_sqlite_monthly_transactions",
            return_value=rows,
        ) as sqlite_read, patch(
            "app.dashboard_repository.get_supabase_monthly_transactions"
        ) as supabase_read:
            result = get_monthly_transactions(USER, "2026-12")

        self.assertEqual(result[0]["category"], "TRAVEL")
        self.assertEqual(result[0]["account_id"], "account-1")
        self.assertEqual(result[0]["account_type"], None)
        self.assertEqual(result[0]["account_subtype"], None)
        sqlite_read.assert_called_once_with("2026-12", environment="sandbox")
        supabase_read.assert_not_called()

    def test_classification_preview_preserves_candidates_without_reliable_evidence(self):
        base = {
            "amount": 100,
            "merchant": "Bank transfer",
            "plaid_category": "TRANSFER_OUT",
            "custom_category": "TRAVEL",
            "account_type": "depository",
            "account_subtype": "checking",
            "pending": False,
        }

        transfer_out = build_transaction_classification_preview(base)
        transfer_in = build_transaction_classification_preview(
            {
                **base,
                "amount": -100,
                "plaid_category": "TRANSFER_IN",
            }
        )
        payment = build_transaction_classification_preview(
            {
                **base,
                "plaid_category": "LOAN_PAYMENTS",
                "merchant": "Card payment",
            }
        )
        income = build_transaction_classification_preview(
            {
                **base,
                "amount": -2500,
                "plaid_category": "INCOME",
                "merchant": "Employer deposit",
            }
        )
        expense = build_transaction_classification_preview(
            {
                **base,
                "plaid_category": "FOOD_AND_DRINK",
                "merchant": "Market",
            }
        )
        refund = build_transaction_classification_preview(
            {
                **base,
                "amount": -20,
                "plaid_category": "GENERAL_MERCHANDISE",
                "merchant": "Merchant REFUND",
            }
        )

        for preview, candidate in (
            (transfer_out, "transfer"),
            (transfer_in, "transfer"),
            (payment, "payment"),
            (income, "income"),
            (expense, "expense"),
            (refund, "refund"),
        ):
            with self.subTest(candidate=candidate):
                self.assertEqual(preview["flow_type"], "ambiguous")
                self.assertEqual(preview["candidate_flow_type"], candidate)
                self.assertTrue(preview["needs_review"])
                self.assertFalse(preview["included_in_spending"])
                self.assertFalse(preview["included_in_income"])
                self.assertFalse(preview["included_in_refunds"])

        self.assertEqual(transfer_out["display_category"], "TRAVEL")
        self.assertEqual(base["custom_category"], "TRAVEL")

    def test_supabase_and_sqlite_context_contracts_match(self):
        supabase_query = RecentTransactionsQuery(rows=[
            {
                "plaid_transaction_id": "transaction-1",
                "item_id": "item-1",
                "amount": Decimal("12.34"),
                "transaction_date": "2026-12-10",
                "category": "FOOD_AND_DRINK",
                "custom_category": "TRAVEL",
                "plaid_primary_category": "FOOD_AND_DRINK",
                "plaid_detailed_category": "FOOD_AND_DRINK_FAST_FOOD",
                "currency_code": "USD",
                "pending": False,
                "accounts": {
                    "id": "account-row-1",
                    "plaid_account_id": "account-1",
                    "type": "credit",
                    "subtype": "credit card",
                    "currency_code": "USD",
                },
            }
        ])
        sqlite_row = (
            "transaction-1",
            "item-1",
            12.34,
            "2026-12-10",
            "FOOD_AND_DRINK",
            "TRAVEL",
            "FOOD_AND_DRINK",
            "FOOD_AND_DRINK_FAST_FOOD",
            "USD",
            0,
            "account-1",
            "account-row-1",
            "credit",
            "credit card",
            "USD",
        )

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=RecentTransactionsClient(supabase_query),
        ):
            from app.dashboard_repository import (
                get_supabase_monthly_transaction_context,
            )
            supabase_result = get_supabase_monthly_transaction_context(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "sqlite",
        ), patch(
            "app.dashboard_repository.get_sqlite_monthly_transaction_context",
            return_value=[sqlite_row],
        ):
            sqlite_result = get_monthly_transaction_context(USER, "2026-12")

        self.assertEqual(supabase_result, sqlite_result)
        self.assertEqual(supabase_result[0]["display_category"], "TRAVEL")
        self.assertIn(
            "accounts!transactions_account_item_owner_fk("
            "id,plaid_account_id,type,subtype,currency_code)",
            supabase_query.selected_fields,
        )

    def test_supabase_reads_paginate_beyond_postgrest_page_size(self):
        query = RecentTransactionsQuery(
            rows=[
                {"transaction_date": "2026-10-12"}
                for _ in range(1000)
            ] + [{"transaction_date": "2026-12-01"}]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_available_months(
                USER_ID,
                USER.access_token,
            )

        self.assertEqual(result, ["2026-12", "2026-10"])
        self.assertEqual(query.range_calls, [(0, 999), (1000, 1999)])

    def test_dashboard_query_filters_production_before_pagination(self):
        query = RecentTransactionsQuery(
            rows=[{"category": "FOOD", "amount": Decimal("12.34")}]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV",
            "production",
        ), patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            result = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
            )

        self.assertEqual(
            result,
            {
                "income": 0.0,
                "expenses": 12.34,
                "refunds": 0.0,
                "net_cash_flow": -12.34,
                "categories": [
                    {
                        "category": "FOOD",
                        "income": 0.0,
                        "expenses": 12.34,
                        "refunds": 0.0,
                        "net": 12.34,
                        "net_cash_flow": -12.34,
                    }
                ],
            },
        )
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("plaid_items.environment", "production"),
                ("excluded_from_dashboard", False),
            ],
        )
        self.assertEqual(query.range_calls, [(0, 999)])

    def test_recent_transactions_route_preserves_response_shape(self):
        rows = [
            (
                "plaid-txn-1",
                "item-1",
                "Market",
                12.34,
                "2026-12-10",
                "FOOD_AND_DRINK",
                "TRAVEL",
                "FOOD_AND_DRINK",
                "FOOD_AND_DRINK_FAST_FOOD",
            )
        ]
        with patch.object(main, "get_recent_transactions", return_value=rows):
            result = main.recent_transactions(USER)

        self.assertEqual(
            result,
            [
                {
                    "id": "plaid-txn-1",
                    "item_id": "item-1",
                    "merchant": "Market",
                    "amount": 12.34,
                    "date": "2026-12-10",
                    "plaid_category": "FOOD_AND_DRINK",
                    "custom_category": "TRAVEL",
                    "category": "TRAVEL",
                    "plaid_primary_category": "FOOD_AND_DRINK",
                    "plaid_detailed_category": "FOOD_AND_DRINK_FAST_FOOD",
                }
            ],
        )
        self.assertEqual(
            result[0]["category"],
            result[0]["custom_category"],
        )

    def test_category_override_routes_validate_set_and_reset(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_dashboard_user] = lambda: USER
        try:
            with patch.object(main, "DASHBOARD_DATA_SOURCE", "sqlite"), patch.object(
                main,
                "DASHBOARD_PLAID_ENV",
                "sandbox",
            ), patch.object(
                main,
                "update_transaction_category",
                return_value=True,
            ) as update_override, patch.object(
                main,
                "reset_transaction_category",
                return_value=True,
            ) as reset_override:
                updated = client.patch(
                    "/transactions/plaid-txn-1/category?item_id=item-1",
                    json={"category": "TRAVEL"},
                )
                invalid = client.patch(
                    "/transactions/plaid-txn-1/category?item_id=item-1",
                    json={"category": "MADE_UP"},
                )
                reset = client.delete(
                    "/transactions/plaid-txn-1/category?item_id=item-1",
                )
        finally:
            main.app.dependency_overrides.pop(main.get_dashboard_user, None)

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["custom_category"], "TRAVEL")
        update_override.assert_called_once_with(
            "plaid-txn-1",
            "item-1",
            "TRAVEL",
            environment="sandbox",
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(reset.status_code, 200)
        self.assertIsNone(reset.json()["custom_category"])
        reset_override.assert_called_once_with(
            "plaid-txn-1",
            "item-1",
            environment="sandbox",
        )

    def test_dashboard_and_category_routes_preserve_response_shapes(self):
        with patch.object(
            main,
            "get_dashboard_data",
            return_value={
                "income": 50.0,
                "expenses": 12.34,
                "refunds": 2.0,
                "net_cash_flow": 39.66,
                "categories": [
                    {
                        "category": "FOOD",
                        "income": 50.0,
                        "expenses": 12.34,
                        "refunds": 2.0,
                        "net": 10.34,
                        "net_cash_flow": 39.66,
                    }
                ],
            },
        ), patch.object(
            main,
            "get_transactions_by_category",
            return_value=[("Market", 12.34, "2026-12-10")],
        ):
            self.assertEqual(
                main.dashboard_data("2026-12", USER),
                {
                    "income": 50.0,
                    "expenses": 12.34,
                    "refunds": 2.0,
                    "net_cash_flow": 39.66,
                    "categories": [
                        {
                            "category": "FOOD",
                            "income": 50.0,
                            "expenses": 12.34,
                            "refunds": 2.0,
                            "net": 10.34,
                            "net_cash_flow": 39.66,
                        }
                    ],
                },
            )
            self.assertEqual(
                main.category_transactions("FOOD", "2026-12", USER),
                [{"merchant": "Market", "amount": 12.34, "date": "2026-12-10"}],
            )

    def test_months_route_preserves_list_response(self):
        with patch.object(
            main,
            "get_available_months",
            return_value=["2026-12", "2026-11"],
        ):
            self.assertEqual(main.months(USER), ["2026-12", "2026-11"])

    def test_monthly_transactions_route_preserves_account_names(self):
        with patch.object(
            main,
            "get_monthly_transactions",
            return_value=[
                {
                    "id": "transaction-1",
                    "item_id": "item-1",
                    "merchant": "Market",
                    "amount": 12.34,
                    "date": "2026-12-10",
                    "plaid_category": "FOOD_AND_DRINK",
                    "custom_category": "TRAVEL",
                    "category": "TRAVEL",
                    "account_id": "account-1",
                    "account_name": None,
                    "account_mask": None,
                    "pending": False,
                }
            ],
        ), patch.object(
            main,
            "list_plaid_items",
            return_value=[
                {
                    "id": "item-1",
                    "accounts": [
                        {
                            "plaid_account_id": "account-1",
                            "name": "Checking",
                            "official_name": "Everyday Checking",
                        }
                    ],
                }
            ],
        ):
            result = main.monthly_transactions("2026-12", USER)

        self.assertEqual(result[0]["account_name"], "Everyday Checking")

    def test_monthly_route_adds_read_only_classification_preview(self):
        rows = [
            {
                "id": "transfer-out",
                "item_id": "item-1",
                "merchant": "Transfer",
                "amount": 100,
                "date": "2026-12-10",
                "plaid_category": "TRANSFER_OUT",
                "custom_category": "TRAVEL",
                "category": "TRAVEL",
                "account_id": "account-1",
                "account_name": "Checking",
                "account_mask": "1234",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
            {
                "id": "transfer-in",
                "item_id": "item-1",
                "merchant": "Transfer",
                "amount": -100,
                "date": "2026-12-10",
                "plaid_category": "TRANSFER_IN",
                "custom_category": None,
                "category": "TRANSFER_IN",
                "account_id": "account-2",
                "account_name": "Savings",
                "account_mask": "5678",
                "account_type": "depository",
                "account_subtype": "savings",
                "pending": False,
            },
        ]

        with patch.object(main, "get_monthly_transactions", return_value=rows):
            result = main.monthly_transactions("2026-12", USER)

        self.assertEqual(
            [
                transaction["classification_preview"]["candidate_flow_type"]
                for transaction in result
            ],
            ["transfer", "transfer"],
        )
        self.assertTrue(
            all(
                transaction["classification_preview"]["flow_type"] == "ambiguous"
                for transaction in result
            )
        )
        self.assertEqual(result[0]["custom_category"], "TRAVEL")
        self.assertNotIn("classification_preview", rows[0])

    def test_dashboard_routes_return_service_unavailable_on_supabase_error(self):
        with patch.object(
            main,
            "get_dashboard_data",
            side_effect=DashboardReadError("Supabase unavailable."),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.dashboard_data("2026-12", USER)

        self.assertEqual(raised.exception.status_code, 503)

    def test_supabase_dashboard_respects_custom_type_transfer_override(self):
        """Verify that custom_type='Transfer' excludes from spending"""
        query = RecentTransactionsQuery(
            rows=[
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": "Transfer",  # User overrode as transfer
                    "amount": Decimal("50.00"),
                    "merchant": "Restaurant",
                    "transaction_date": "2026-12-10",
                },
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": None,  # Normal expense
                    "amount": Decimal("25.00"),
                    "merchant": "Cafe",
                    "transaction_date": "2026-12-09",
                },
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            dashboard = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        # Only the normal expense should be counted, transfer should be skipped
        self.assertEqual(dashboard["expenses"], 25.0)
        self.assertEqual(dashboard["income"], 0.0)
        self.assertEqual(dashboard["net_cash_flow"], -25.0)

    def test_supabase_dashboard_respects_custom_type_payment_override(self):
        """Verify that custom_type='Payment' excludes from spending"""
        query = RecentTransactionsQuery(
            rows=[
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": "Payment",  # User reclassified as payment
                    "amount": Decimal("150.00"),
                    "merchant": "Credit Card Payment",
                    "transaction_date": "2026-12-10",
                },
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": None,
                    "amount": Decimal("30.00"),
                    "merchant": "Groceries",
                    "transaction_date": "2026-12-09",
                },
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            dashboard = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        # Only groceries should count, payment should be excluded
        self.assertEqual(dashboard["expenses"], 30.0)

    def test_supabase_dashboard_respects_custom_type_income_override(self):
        """Verify that custom_type='Income' routes to income bucket"""
        query = RecentTransactionsQuery(
            rows=[
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": "Income",  # User reclassified as income
                    "amount": Decimal("-100.00"),  # Negative = inflow
                    "merchant": "Cashback",
                    "transaction_date": "2026-12-10",
                },
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            dashboard = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        self.assertEqual(dashboard["income"], 100.0)
        self.assertEqual(dashboard["expenses"], 0.0)
        self.assertEqual(dashboard["refunds"], 0.0)

    def test_supabase_dashboard_respects_custom_type_refund_override(self):
        """Verify that custom_type='Refund' routes to refunds bucket"""
        query = RecentTransactionsQuery(
            rows=[
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": "Refund",  # User reclassified as refund
                    "amount": Decimal("-50.00"),  # Negative = inflow
                    "merchant": "Store Return",
                    "transaction_date": "2026-12-10",
                },
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": None,
                    "amount": Decimal("75.00"),
                    "merchant": "Restaurant",
                    "transaction_date": "2026-12-09",
                },
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            dashboard = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        self.assertEqual(dashboard["expenses"], 75.0)
        self.assertEqual(dashboard["refunds"], 50.0)
        self.assertEqual(dashboard["income"], 0.0)

    def test_supabase_dashboard_null_custom_type_uses_category_logic(self):
        """Verify backward compatibility when custom_type is NULL"""
        query = RecentTransactionsQuery(
            rows=[
                {
                    "category": "TRANSFER_IN",
                    "custom_category": None,
                    "custom_type": None,  # NULL = use computed type
                    "amount": Decimal("500.00"),
                    "merchant": "Transfer",
                    "transaction_date": "2026-12-10",
                },
                {
                    "category": "INCOME",
                    "custom_category": None,
                    "custom_type": None,
                    "amount": Decimal("-1000.00"),
                    "merchant": "Salary",
                    "transaction_date": "2026-12-01",
                },
                {
                    "category": "FOOD_AND_DRINK",
                    "custom_category": None,
                    "custom_type": None,
                    "amount": Decimal("25.00"),
                    "merchant": "Coffee",
                    "transaction_date": "2026-12-09",
                },
            ]
        )
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            dashboard = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        # Transfer should be skipped, income counted, expense counted
        self.assertEqual(dashboard["expenses"], 25.0)
        self.assertEqual(dashboard["income"], 1000.0)
        self.assertEqual(dashboard["net_cash_flow"], 975.0)

    def test_supabase_type_update_is_user_and_item_scoped(self):
        """Verify that transaction type updates are properly scoped"""
        query = RecentTransactionsQuery(rows=[{"id": "transaction-row-id"}])
        client = RecentTransactionsClient(query)

        with patch(
            "app.supabase_client.get_supabase_user_client",
            return_value=client,
        ):
            from app.supabase_client import update_supabase_transaction_type

            updated = update_supabase_transaction_type(
                USER_ID,
                USER.access_token,
                "plaid-txn-1",
                "item-1",
                "Transfer",
            )

        self.assertTrue(updated)
        self.assertEqual(query.update_payload, {"custom_type": "Transfer"})
        self.assertEqual(query.selected_fields, "id")
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("item_id", "item-1"),
                ("plaid_transaction_id", "plaid-txn-1"),
            ],
        )

    def test_supabase_type_reset_clears_only_the_override(self):
        """Verify that reset sets custom_type to NULL"""
        query = RecentTransactionsQuery(rows=[{"id": "transaction-row-id"}])
        client = RecentTransactionsClient(query)

        with patch(
            "app.supabase_client.get_supabase_user_client",
            return_value=client,
        ):
            from app.supabase_client import reset_supabase_transaction_type

            reset = reset_supabase_transaction_type(
                USER_ID,
                USER.access_token,
                "plaid-txn-1",
                "item-1",
            )

        self.assertTrue(reset)
        self.assertEqual(query.update_payload, {"custom_type": None})

    def test_supabase_dashboard_query_includes_custom_type_field(self):
        """Regression test: Verify get_supabase_dashboard_data retrieves custom_type from query"""
        # Create transaction with custom_type override - Transfer overridden to Expense
        query = RecentTransactionsQuery(rows=[
            {
                "category": "TRANSFER_OUT",
                "custom_category": None,
                "amount": -500.0,
                "custom_type": "Expense",  # Override: treat transfer as expense
            }
        ])
        client = RecentTransactionsClient(query)

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=client,
        ):
            dashboard = get_supabase_dashboard_data(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        # Verify custom_type was included in query fields
        # The query should have included custom_type in its fields
        self.assertIn("custom_type", query.selected_fields)

        # With custom_type="Expense", the transfer should be counted as an expense (500.0)
        # not excluded as a transfer
        self.assertEqual(dashboard["expenses"], 500.0)
        self.assertEqual(dashboard["income"], 0.0)
        self.assertEqual(dashboard["net_cash_flow"], -500.0)

    def test_phase3_effective_category_prioritizes_custom_over_plaid_detailed_over_primary(self):
        """
        Phase 3 test: Verify effective category logic prioritizes user overrides
        over Plaid categories and uses detailed category when available.
        """
        # Test with SQLite dashboard query that now returns 6-tuple format
        # (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)

        # Simulate rows from get_dashboard_transactions with Plaid categories
        rows = [
            # Row 1: User override should take precedence
            (100.0, "FOOD_AND_DRINK", "Family > Child Support", None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_FAST_FOOD"),

            # Row 2: Plaid detailed should be used when no override
            (50.0, "SHOPPING", None, None, "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ELECTRONICS"),

            # Row 3: Plaid primary used when no detailed
            (25.0, "TRAVEL", None, None, "TRAVEL", None),

            # Row 4: Fallback to category field
            (10.0, "FOOD_AND_DRINK", None, None, None, None),
        ]

        from app.dashboard_repository import _summarize_finances
        result = _summarize_finances(rows)

        # Verify expenses are calculated correctly
        # All rows are expenses, so total should be 185.0
        self.assertEqual(result["expenses"], 185.0)

        # Verify effective categories are used in the category breakdown
        categories = {c["category"]: c for c in result["categories"]}

        # Category 1: User override grouped under Family
        self.assertIn("Family", categories)
        self.assertEqual(categories["Family"]["expenses"], 100.0)

        # Category 2: Plaid detailed category grouped under Lifestyle & Entertainment
        self.assertIn("Lifestyle & Entertainment", categories)
        self.assertEqual(categories["Lifestyle & Entertainment"]["expenses"], 50.0)

        # Category 3: Plaid primary category mapped to Travel
        self.assertIn("Travel", categories)
        self.assertEqual(categories["Travel"]["expenses"], 25.0)

        # Category 4: Fallback grouped under Food & Drink
        self.assertIn("Food & Drink", categories)
        self.assertEqual(categories["Food & Drink"]["expenses"], 10.0)

    def test_phase3_dict_rows_with_plaid_categories(self):
        """
        Phase 3 test: Verify _summarize_finances handles dict rows
        (from Supabase) with plaid_primary_category and plaid_detailed_category.
        """
        # Simulate rows from Supabase dashboard query (dict format)
        rows = [
            {
                "amount": 100.0,
                "category": "FOOD_AND_DRINK",
                "custom_category": "Family > Child Support",
                "custom_type": None,
                "plaid_primary_category": "FOOD_AND_DRINK",
                "plaid_detailed_category": "FOOD_AND_DRINK_FAST_FOOD",
            },
            {
                "amount": 50.0,
                "category": "SHOPPING",
                "custom_category": None,
                "custom_type": None,
                "plaid_primary_category": "GENERAL_MERCHANDISE",
                "plaid_detailed_category": "GENERAL_MERCHANDISE_ELECTRONICS",
            },
        ]

        from app.dashboard_repository import _summarize_finances
        result = _summarize_finances(rows)

        # Verify expenses
        self.assertEqual(result["expenses"], 150.0)

        # Verify effective categories are used
        # With the new grouping, categories are grouped under their parent OlliDash groups
        categories = {c["category"]: c for c in result["categories"]}
        self.assertIn("Family", categories)
        self.assertEqual(categories["Family"]["expenses"], 100.0)
        self.assertIn("Lifestyle & Entertainment", categories)
        self.assertEqual(categories["Lifestyle & Entertainment"]["expenses"], 50.0)

    def test_phase3_category_validation_accepts_primary_categories(self):
        """
        Phase 3 test: Verify category validation accepts primary categories.
        """
        from app.main import _is_valid_category

        # All primary categories should be valid
        for category in [
            "FOOD_AND_DRINK",
            "ENTERTAINMENT",
            "TRANSFER_OUT",
            "INCOME",
            "Unknown",
        ]:
            self.assertTrue(_is_valid_category(category), f"{category} should be valid")

    def test_phase3_category_validation_accepts_plaid_detailed_categories(self):
        """
        Phase 3 test: Verify category validation accepts Plaid detailed categories.
        """
        from app.main import _is_valid_category

        # Sample detailed categories should be valid
        for category in [
            "FOOD_AND_DRINK_FAST_FOOD",
            "FOOD_AND_DRINK_RESTAURANT",
            "GENERAL_MERCHANDISE_ELECTRONICS",
            "ENTERTAINMENT_MUSIC_AND_AUDIO",
            "INCOME_SALARY",
        ]:
            self.assertTrue(_is_valid_category(category), f"{category} should be valid")

    def test_phase3_category_validation_accepts_user_hierarchical_categories(self):
        """
        Phase 3 test: Verify category validation accepts user-defined hierarchical categories.
        """
        from app.main import _is_valid_category

        # User-defined hierarchical categories should be valid
        for category in [
            "Family > Child Support",
            "Family > Medical",
            "Work > Software Development",
            "Investments > Stocks",
            "Home > Maintenance > Plumbing",
        ]:
            self.assertTrue(_is_valid_category(category), f"{category} should be valid")

    def test_phase3_category_validation_rejects_invalid_categories(self):
        """
        Phase 3 test: Verify category validation rejects invalid categories.
        """
        from app.main import _is_valid_category

        # Invalid categories should be rejected
        for category in [
            "MADE_UP",
            "",
            None,
            "Family >",  # Incomplete hierarchy (empty part after strip)
            "> Child Support",  # Missing first part (empty before >)
            "Single",  # No hierarchy separator
        ]:
            self.assertFalse(_is_valid_category(category), f"{category} should be invalid")

    def test_phase3_category_endpoint_accepts_detailed_categories(self):
        """
        Phase 3 test: Verify category PATCH endpoint accepts Plaid detailed categories.
        """
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_dashboard_user] = lambda: USER
        try:
            with patch.object(main, "DASHBOARD_DATA_SOURCE", "sqlite"), patch.object(
                main, "DASHBOARD_PLAID_ENV", "sandbox"
            ), patch.object(
                main, "update_transaction_category", return_value=True
            ) as update_override:
                # Test with Plaid detailed category
                response = client.patch(
                    "/transactions/plaid-txn-1/category?item_id=item-1",
                    json={"category": "FOOD_AND_DRINK_FAST_FOOD"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["custom_category"], "FOOD_AND_DRINK_FAST_FOOD")
                update_override.assert_called_once_with(
                    "plaid-txn-1",
                    "item-1",
                    "FOOD_AND_DRINK_FAST_FOOD",
                    environment="sandbox",
                )
        finally:
            main.app.dependency_overrides.pop(main.get_dashboard_user, None)

    def test_phase3_category_endpoint_accepts_user_hierarchical_categories(self):
        """
        Phase 3 test: Verify category PATCH endpoint accepts user-defined hierarchical categories.
        """
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_dashboard_user] = lambda: USER
        try:
            with patch.object(main, "DASHBOARD_DATA_SOURCE", "sqlite"), patch.object(
                main, "DASHBOARD_PLAID_ENV", "sandbox"
            ), patch.object(
                main, "update_transaction_category", return_value=True
            ) as update_override:
                # Test with user-defined hierarchical category
                response = client.patch(
                    "/transactions/plaid-txn-1/category?item_id=item-1",
                    json={"category": "Family > Child Support"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["custom_category"], "Family > Child Support")
                update_override.assert_called_once_with(
                    "plaid-txn-1",
                    "item-1",
                    "Family > Child Support",
                    environment="sandbox",
                )
        finally:
            main.app.dependency_overrides.pop(main.get_dashboard_user, None)

    def test_phase3_transaction_categories_endpoint_includes_detailed_categories(self):
        """
        Phase 3 test: Verify /transaction-categories endpoint includes Plaid detailed categories.
        """
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_dashboard_user] = lambda: USER
        try:
            response = client.get("/transaction-categories")
            self.assertEqual(response.status_code, 200)
            data = response.json()

            # Response should be an object with categories and mapping
            self.assertIsInstance(data, dict)
            self.assertIn("categories", data)
            self.assertIn("detailedByPrimary", data)

            categories = data["categories"]
            detailed_by_primary = data["detailedByPrimary"]

            # Should include primary categories
            self.assertIn("FOOD_AND_DRINK", categories)
            self.assertIn("ENTERTAINMENT", categories)

            # Should include detailed categories
            self.assertIn("FOOD_AND_DRINK_FAST_FOOD", categories)
            self.assertIn("GENERAL_MERCHANDISE_ELECTRONICS", categories)
            self.assertIn("INCOME_SALARY", categories)

            # Categories should be sorted
            self.assertEqual(categories, sorted(categories))

            # Mapping should be correct
            self.assertIn("FOOD_AND_DRINK", detailed_by_primary)
            self.assertIn("FOOD_AND_DRINK_FAST_FOOD", detailed_by_primary["FOOD_AND_DRINK"])
            self.assertIn("ENTERTAINMENT_CASINOS_AND_GAMBLING", detailed_by_primary["ENTERTAINMENT"])
        finally:
            main.app.dependency_overrides.pop(main.get_dashboard_user, None)

    def test_phase3_category_override_survives_simulated_plaid_sync(self):
        """
        Phase 3 test: Verify user category override persists when Plaid updates detailed categories.

        Scenario:
        1. Transaction initially has Plaid primary category "FOOD_AND_DRINK"
           and detailed category "FOOD_AND_DRINK_FAST_FOOD"
        2. User overrides to "Family > Child Support"
        3. Plaid sync updates transaction with new detailed category "FOOD_AND_DRINK_RESTAURANT"
        4. User's override "Family > Child Support" should still be applied
        """
        # Simulate SQLite rows with custom override and new Plaid detailed category
        rows = [
            # (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
            (100.0, "FOOD_AND_DRINK", "Family > Child Support", None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANT"),
        ]

        from app.dashboard_repository import _summarize_finances
        result = _summarize_finances(rows)

        # Verify expenses are calculated correctly
        self.assertEqual(result["expenses"], 100.0)

        # Verify effective category uses the user's override, not the new Plaid detailed category
        # With the new grouping, custom categories like "Family > Child Support" are grouped under "Family"
        categories = {c["category"]: c for c in result["categories"]}
        self.assertIn("Family", categories)
        self.assertEqual(categories["Family"]["expenses"], 100.0)

    def test_regression_pennymac_mortgage_remains_expense(self):
        """
        Regression test: Pennymac mortgage with custom_category override is counted as expense.

        Scenario:
        - Plaid category: LOAN_PAYMENTS
        - Custom category: RENT_AND_UTILITIES (user override for housing)
        - Custom type: null (no type override)

        Expected: Counted as an expense under Housing & Home, not a payment.
        """
        rows = [
            # (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
            (1500.0, "LOAN_PAYMENTS", "RENT_AND_UTILITIES", None, "LOAN_PAYMENTS", "LOAN_PAYMENTS"),
        ]

        from app.dashboard_repository import _summarize_finances
        result = _summarize_finances(rows)

        # Mortgage should be in expenses, not payments
        self.assertEqual(result["expenses"], 1500.0)
        self.assertEqual(result["income"], 0.0)
        self.assertEqual(result["refunds"], 0.0)

        # Verify it's grouped under Housing & Home (via RENT_AND_UTILITIES mapping)
        categories = {c["category"]: c for c in result["categories"]}
        self.assertIn("Housing & Home", categories)
        self.assertEqual(categories["Housing & Home"]["expenses"], 1500.0)

    def test_regression_payments_excluded_from_spending(self):
        """
        Regression test: Payment transactions are excluded from spending calculations.

        Scenario:
        - Credit card payment from checking account
        - Plaid category: LOAN_PAYMENTS
        - No custom override
        
        Expected: Classified as payment, excluded from spending total.
        """
        rows = [
            # (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
            (500.0, "LOAN_PAYMENTS", None, None, "LOAN_PAYMENTS", "LOAN_PAYMENTS"),
        ]

        from app.dashboard_repository import _summarize_finances
        result = _summarize_finances(rows)

        # Payment should NOT be in expenses or any financial category
        self.assertEqual(result["expenses"], 0.0)
        self.assertEqual(result["income"], 0.0)
        self.assertEqual(result["refunds"], 0.0)

        # Categories should be empty (payment excluded)
        self.assertEqual(len(result["categories"]), 0)

    def test_regression_transfers_excluded_from_spending(self):
        """
        Regression test: Transfer transactions are excluded from spending calculations.

        Scenario:
        - Transfer from checking to savings
        - Plaid category: TRANSFER_OUT
        - No custom override

        Expected: Classified as transfer, excluded from spending total.
        """
        rows = [
            # (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
            (300.0, "TRANSFER_OUT", None, None, "TRANSFER_OUT", "TRANSFER_OUT"),
        ]

        from app.dashboard_repository import _summarize_finances
        result = _summarize_finances(rows)

        # Transfer should NOT be in expenses or any financial category
        self.assertEqual(result["expenses"], 0.0)
        self.assertEqual(result["income"], 0.0)
        self.assertEqual(result["refunds"], 0.0)

        # Categories should be empty (transfer excluded)
        self.assertEqual(len(result["categories"]), 0)

    def test_regression_category_drilldown_matches_dashboard_spending(self):
        """
        Regression test: Category drill-down returns only spending transactions,
        matching the dashboard's spending total for that category.

        Scenario:
        - Multiple Transportation transactions:
          * $500 expense (Gasoline)
          * $200 payment (auto loan) - should be excluded
          * $50 expense (Parking)
        
        Expected dashboard Transportation total: $550 (expenses only)
        Expected drill-down for Transportation: Same 2 expense transactions ($550)
        """
        rows = [
            # (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
            (500.0, "TRANSPORTATION", "Transportation > Gasoline / Fuel", None, "TRANSPORTATION", "TRANSPORTATION_GAS"),
            (200.0, "LOAN_PAYMENTS", None, None, "LOAN_PAYMENTS", "LOAN_PAYMENTS"),  # Payment, not in Transportation
            (50.0, "TRANSPORTATION", "Transportation > Parking & Tolls", None, "TRANSPORTATION", "TRANSPORTATION_PARKING"),
        ]

        from app.dashboard_repository import _summarize_finances, _get_effective_type, _transaction_matches_grouping_category
        
        # Verify dashboard spending calculation
        dashboard_result = _summarize_finances(rows)
        
        # Transportation should include only the two expenses ($500 + $50)
        categories = {c["category"]: c for c in dashboard_result["categories"]}
        self.assertIn("Transportation", categories)
        self.assertEqual(categories["Transportation"]["expenses"], 550.0)

        # Verify drill-down logic would return same transactions
        drill_down_rows = [
            row for row in rows
            if _transaction_matches_grouping_category(
                {"category": row[1], "custom_category": row[2]}, 
                "Transportation"
            ) and _get_effective_type({"category": row[1], "custom_category": row[2], "custom_type": row[3], "amount": row[0]}) not in {"payment", "transfer"}
        ]
        
        # Should have 2 transactions (excludes the payment)
        self.assertEqual(len(drill_down_rows), 2)
        total_drilled = sum(row[0] for row in drill_down_rows)
        self.assertEqual(total_drilled, 550.0)

    def test_regression_refunds_reduce_spending(self):
        """
        Regression test: Refund transactions reduce spending calculations.

        Scenario:
        - $100 expense
        - $50 refund (negative amount = refund)

        Expected: 
        - Expenses: $100
        - Refunds: $50
        - Net spending: $50
        """
        rows = [
            # (amount, category, custom_category, custom_type, plaid_primary, plaid_detailed)
            (100.0, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANTS"),
            (-50.0, "FOOD_AND_DRINK", None, None, "FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANTS"),  # Negative = refund
        ]

        from app.dashboard_repository import _summarize_finances
        result = _summarize_finances(rows)

        # Both should be counted: $100 expense and $50 refund
        self.assertEqual(result["expenses"], 100.0)
        self.assertEqual(result["refunds"], 50.0)
        self.assertEqual(result["net_cash_flow"], -50.0)  # refunds + income - expenses

        # Verify by category
        categories = {c["category"]: c for c in result["categories"]}
        self.assertIn("Food & Drink", categories)
        self.assertEqual(categories["Food & Drink"]["expenses"], 100.0)
        self.assertEqual(categories["Food & Drink"]["refunds"], 50.0)
        self.assertEqual(categories["Food & Drink"]["net"], 50.0)


if __name__ == "__main__":
    unittest.main()
