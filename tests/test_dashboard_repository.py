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
    _summarize_finances,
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
    get_transaction_classification,
    get_transactions_by_category,
)
from app.supabase_client import (
    SupabaseNotConfiguredError,
    SupabaseReadError,
    compare_and_set_supabase_flow,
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
        self.rpc_name = None
        self.rpc_payload = None

    def table(self, name):
        self.table_name = name
        return self.query

    def rpc(self, name, payload):
        self.rpc_name = name
        self.rpc_payload = payload
        return SimpleNamespace(
            execute=lambda: SimpleNamespace(data=self.query.rows[0])
        )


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
            "transaction_date,category,custom_category,custom_flow_type,"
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
                    None,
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
                        "category": "TRAVEL",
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
                ("gte", "transaction_date", "2026-11-28"),
                ("lt", "transaction_date", "2027-01-04"),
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
                        "category": "FOOD_AND_DRINK",
                        "income": 0.0,
                        "expenses": 20.0,
                        "refunds": 5.0,
                        "net": 15.0,
                        "net_cash_flow": -15.0,
                    },
                    {
                        "category": "INCOME",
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
            (20.0, "FOOD_AND_DRINK", None),
            (-5.0, "FOOD_AND_DRINK", None),
            (100.0, "TRANSFER_OUT", None),
            (-100.0, "TRANSFER_IN", None),
        ]
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "sqlite",
        ), patch(
            "app.dashboard_repository.DASHBOARD_PLAID_ENV",
            "sandbox",
        ), patch(
            "app.dashboard_repository.get_sqlite_dashboard_transaction_context",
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
                        "category": "FOOD_AND_DRINK",
                        "income": 0.0,
                        "expenses": 20.0,
                        "refunds": 5.0,
                        "net": 15.0,
                        "net_cash_flow": -15.0,
                    },
                    {
                        "category": "INCOME",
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

    def test_sqlite_category_overrides_do_not_change_financial_flow(self):
        original_rows = [
            (-250.0, "INCOME", None),
            (-5.0, "GENERAL_MERCHANDISE", None),
            (20.0, "FOOD_AND_DRINK", None),
            (100.0, "TRANSFER_OUT", None),
            (-100.0, "TRANSFER_IN", None),
        ]
        overridden_rows = [
            (-250.0, "INCOME", "TRAVEL"),
            (-5.0, "GENERAL_MERCHANDISE", "INCOME"),
            (20.0, "FOOD_AND_DRINK", "MEDICAL"),
            (100.0, "TRANSFER_OUT", "ENTERTAINMENT"),
            (-100.0, "TRANSFER_IN", "RENT_AND_UTILITIES"),
        ]

        original = _summarize_finances(original_rows)
        overridden = _summarize_finances(overridden_rows)

        for field in ("income", "expenses", "refunds", "net_cash_flow"):
            self.assertEqual(overridden[field], original[field])
        self.assertEqual(overridden["income"], 250.0)
        self.assertEqual(overridden["expenses"], 20.0)
        self.assertEqual(overridden["refunds"], 5.0)
        self.assertEqual(
            {
                category["category"]
                for category in overridden["categories"]
            },
            {"TRAVEL", "INCOME", "MEDICAL"},
        )

    def test_sqlite_dashboard_uses_custom_flow_for_effective_totals(self):
        rows = [
            (
                "rent",
                "item-1",
                -1500.0,
                "2026-12-10",
                "TRANSFER_IN",
                "RENTAL_INCOME",
                "income",
                "USD",
                0,
                "account-1",
                "account-row-1",
                "depository",
                "checking",
                "USD",
            )
        ]
        with patch(
            "app.dashboard_repository."
            "DASHBOARD_DATA_SOURCE",
            "sqlite",
        ), patch(
            "app.dashboard_repository.get_sqlite_dashboard_transaction_context",
            return_value=rows,
        ):
            result = get_dashboard_data(USER, "2026-12")

        self.assertEqual(result["income"], 1500.0)
        self.assertEqual(result["expenses"], 0.0)
        self.assertEqual(result["categories"][0]["category"], "RENTAL_INCOME")
        self.assertEqual(result["categories"][0]["income"], 1500.0)

    def test_not_evaluated_category_overrides_do_not_change_financial_flow(self):
        rows = [
            {
                "amount": -250,
                "plaid_category": "INCOME",
                "custom_category": "TRAVEL",
                "account_type": "unsupported",
            },
            {
                "amount": -5,
                "plaid_category": "GENERAL_MERCHANDISE",
                "custom_category": "INCOME",
                "account_type": "unsupported",
            },
            {
                "amount": 20,
                "plaid_category": "FOOD_AND_DRINK",
                "custom_category": "MEDICAL",
                "account_type": "unsupported",
            },
            {
                "amount": 100,
                "plaid_category": "TRANSFER_OUT",
                "custom_category": "ENTERTAINMENT",
                "account_type": "unsupported",
            },
        ]

        result = _summarize_finances(rows)

        self.assertEqual(result["income"], 250.0)
        self.assertEqual(result["expenses"], 20.0)
        self.assertEqual(result["refunds"], 5.0)
        self.assertEqual(result["net_cash_flow"], 235.0)
        self.assertEqual(
            {
                category["category"]
                for category in result["categories"]
            },
            {"TRAVEL", "INCOME", "MEDICAL"},
        )

    def test_custom_flow_corrections_change_totals_without_changing_categories(self):
        result = _summarize_finances([
            {
                "id": "rent",
                "item_id": "checking",
                "account_id": "checking-account",
                "amount": -1500,
                "date": "2026-12-12",
                "merchant": "ZELLE FROM TENANT",
                "plaid_category": "TRANSFER_IN",
                "custom_category": "RENTAL_INCOME",
                "custom_flow_type": "income",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
            {
                "id": "child-support",
                "item_id": "checking",
                "account_id": "checking-account",
                "amount": 700,
                "date": "2026-12-13",
                "merchant": "ZELLE CHILD SUPPORT",
                "plaid_category": "TRANSFER_OUT",
                "custom_category": "FAMILY_EXPENSES_CHILD_SUPPORT",
                "custom_flow_type": None,
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
            {
                "id": "pending-rent",
                "item_id": "checking",
                "account_id": "checking-account",
                "amount": -1500,
                "date": "2026-12-14",
                "merchant": "ZELLE FROM TENANT",
                "plaid_category": "TRANSFER_IN",
                "custom_category": "RENTAL_INCOME",
                "custom_flow_type": "income",
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": True,
            },
        ])

        self.assertEqual(result["income"], 1500.0)
        self.assertEqual(result["expenses"], 700.0)
        self.assertEqual(result["refunds"], 0.0)
        self.assertEqual(result["net_cash_flow"], 800.0)
        self.assertEqual(
            {
                row["category"]: (row["income"], row["expenses"])
                for row in result["categories"]
            },
            {
                "FAMILY_EXPENSES_CHILD_SUPPORT": (0.0, 700.0),
                "RENTAL_INCOME": (1500.0, 0.0),
            },
        )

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
                        "category": "FOOD_AND_DRINK",
                        "income": 0.0,
                        "expenses": 7.66,
                        "refunds": 0.0,
                        "net": 7.66,
                        "net_cash_flow": -7.66,
                    },
                    {
                        "category": "TRAVEL",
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

    def test_supabase_flow_edit_uses_guarded_rpc_and_revision_receipt(self):
        query = RecentTransactionsQuery(rows=[{"category_revision": 2}])
        client = RecentTransactionsClient(query)

        with patch(
            "app.supabase_client.get_supabase_user_client",
            return_value=client,
        ):
            result = compare_and_set_supabase_flow(
                USER.access_token,
                "00000000-0000-0000-0000-000000000020",
                "item-1",
                "sandbox",
                "plaid-txn-1",
                1,
                "income",
            )

        self.assertEqual(result, 2)
        self.assertEqual(client.rpc_name, "compare_and_set_transaction_flow")
        self.assertEqual(client.rpc_payload, {
            "p_operation_id": "00000000-0000-0000-0000-000000000020",
            "p_item_id": "item-1",
            "p_environment": "sandbox",
            "p_transaction_id": "plaid-txn-1",
            "p_expected_revision": 1,
            "p_flow_type": "income",
        })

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
        self.assertEqual(result[0]["id"], "transaction-0")
        self.assertEqual(result[0]["category"], "TRAVEL")
        self.assertEqual(result[0]["account_name"], "Everyday Checking")
        self.assertEqual(result[0]["account_mask"], "1234")
        self.assertEqual(
            result[0]["classification_preview"]["flow_type"],
            "expense",
        )
        self.assertEqual(
            query.date_filters,
            [
                ("gte", "transaction_date", "2026-11-28"),
                ("lt", "transaction_date", "2027-01-04"),
            ],
        )
        self.assertEqual(
            query.ordering,
            [("transaction_date", True), ("id", False)],
        )
        self.assertEqual(query.range_calls, [(0, 999), (1000, 1999)])

    def test_monthly_payment_match_uses_adjacent_month_context(self):
        query = RecentTransactionsQuery(rows=[
            {
                "plaid_transaction_id": "bank-payment",
                "item_id": "bank",
                "merchant": "ROBINHOOD PAYMENT",
                "amount": Decimal("300.00"),
                "transaction_date": "2026-11-30",
                "category": "LOAN_PAYMENTS",
                "custom_category": None,
                "pending": False,
                "accounts": {
                    "plaid_account_id": "checking",
                    "type": "depository",
                    "subtype": "checking",
                },
            },
            {
                "plaid_transaction_id": "card-payment",
                "item_id": "robinhood",
                "merchant": None,
                "amount": Decimal("-300.00"),
                "transaction_date": "2026-12-01",
                "category": "LOAN_PAYMENTS",
                "custom_category": None,
                "pending": False,
                "accounts": {
                    "plaid_account_id": "card",
                    "type": "credit",
                    "subtype": "credit card",
                },
            },
        ])

        with patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=RecentTransactionsClient(query),
        ):
            result = get_supabase_monthly_transactions(
                USER_ID,
                USER.access_token,
                "2026-12",
            )

        self.assertEqual([row["id"] for row in result], ["card-payment"])
        self.assertEqual(
            result[0]["classification_preview"]["flow_type"],
            "payment",
        )
        self.assertFalse(
            result[0]["classification_preview"]["needs_review"],
        )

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
                "account-1",
                0,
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

    def test_classification_preview_uses_reliable_plaid_metadata(self):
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

        for preview, candidate, flow_type, needs_review in (
            (transfer_out, "transfer", "ambiguous", True),
            (transfer_in, "transfer", "ambiguous", True),
            (payment, "payment", "ambiguous", True),
            (income, "income", "income", False),
            (expense, "expense", "expense", False),
            (refund, "refund", "refund", False),
        ):
            with self.subTest(candidate=candidate, flow_type=flow_type):
                self.assertEqual(preview["flow_type"], flow_type)
                self.assertEqual(preview["needs_review"], needs_review)
                if flow_type != "ambiguous":
                    continue
                self.assertEqual(preview["candidate_flow_type"], candidate)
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

    def test_transaction_classification_reads_effective_flow_after_correction(self):
        query = RecentTransactionsQuery(rows=[{
            "plaid_transaction_id": "transaction-1",
            "item_id": "item-1",
            "merchant": "Zelle tenant",
            "amount": Decimal("-1500.00"),
            "transaction_date": "2026-12-10",
            "category": "TRANSFER_IN",
            "custom_category": "RENTAL_INCOME",
            "custom_flow_type": "income",
            "pending": False,
            "accounts": {
                "id": "account-row-1",
                "plaid_account_id": "account-1",
                "type": "depository",
                "subtype": "checking",
            },
        }])
        with patch(
            "app.dashboard_repository.DASHBOARD_DATA_SOURCE",
            "supabase",
        ), patch(
            "app.dashboard_repository.get_supabase_user_client",
            return_value=RecentTransactionsClient(query),
        ):
            preview = get_transaction_classification(
                USER,
                "transaction-1",
                "item-1",
            )

        self.assertEqual(preview["automatic_flow_type"], "ambiguous")
        self.assertEqual(preview["flow_type"], "income")
        self.assertEqual(preview["custom_flow_type"], "income")
        self.assertTrue(preview["included_in_income"])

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
            )
        ]
        with patch.object(
            main, "get_recent_transactions", return_value=rows
        ), patch.object(
            main,
            "monthly_transactions",
            return_value=[{
                "id": "plaid-txn-1",
                "item_id": "item-1",
                "classification_preview": {
                    "flow_type": "expense",
                    "needs_review": False,
                },
            }],
        ):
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
                    "custom_flow_type": None,
                    "category": "TRAVEL",
                    "classification_preview": {
                        "flow_type": "expense",
                        "needs_review": False,
                    },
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

    def test_flow_override_routes_set_reset_and_return_effective_classification(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_dashboard_user] = lambda: USER
        try:
            with patch.object(
                main, "PLAID_SYNC_REVISIONS_ENABLED", True
            ), patch.object(
                main, "PLAID_SYNC_TOMBSTONES_ENABLED", True
            ), patch.object(
                main, "DASHBOARD_DATA_SOURCE", "supabase"
            ), patch.object(
                main,
                "compare_and_set_supabase_flow",
                side_effect=[4, 5],
            ) as flow_edit, patch.object(
                main,
                "get_transaction_classification",
                side_effect=[
                    {
                        "automatic_flow_type": "transfer",
                        "flow_type": "income",
                        "effective_flow_type": "income",
                    },
                    {
                        "automatic_flow_type": "transfer",
                        "flow_type": "transfer",
                        "effective_flow_type": "transfer",
                    },
                ],
            ):
                updated = client.patch(
                    "/transactions/plaid-txn-1/flow",
                    params={
                        "item_id": "item-1",
                        "expected_revision": 3,
                        "operation_id": "00000000-0000-0000-0000-000000000010",
                    },
                    json={"flow_type": "income"},
                )
                reset = client.delete(
                    "/transactions/plaid-txn-1/flow",
                    params={
                        "item_id": "item-1",
                        "expected_revision": 4,
                        "operation_id": "00000000-0000-0000-0000-000000000011",
                    },
                )
        finally:
            main.app.dependency_overrides.pop(main.get_dashboard_user, None)

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json(), {
            "transaction_id": "plaid-txn-1",
            "custom_flow_type": "income",
            "automatic_flow_type": "transfer",
            "flow_type": "income",
            "effective_flow_type": "income",
            "is_flow_override": True,
            "category_revision": 4,
        })
        self.assertEqual(reset.status_code, 200)
        self.assertEqual(reset.json(), {
            "transaction_id": "plaid-txn-1",
            "custom_flow_type": None,
            "automatic_flow_type": "transfer",
            "flow_type": "transfer",
            "effective_flow_type": "transfer",
            "is_flow_override": False,
            "category_revision": 5,
        })
        self.assertEqual(flow_edit.call_count, 2)

    def test_flow_override_route_validates_and_maps_safe_errors(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_dashboard_user] = lambda: USER
        try:
            with patch.object(
                main, "PLAID_SYNC_REVISIONS_ENABLED", True
            ), patch.object(
                main, "PLAID_SYNC_TOMBSTONES_ENABLED", True
            ), patch.object(
                main, "DASHBOARD_DATA_SOURCE", "supabase"
            ):
                invalid = client.patch(
                    "/transactions/plaid-txn-1/flow",
                    params={
                        "item_id": "item-1",
                        "expected_revision": 0,
                        "operation_id": "00000000-0000-0000-0000-000000000012",
                    },
                    json={"flow_type": "savings"},
                )
                with patch.object(
                    main,
                    "compare_and_set_supabase_flow",
                    side_effect=main.SupabaseFlowConflictError(),
                ):
                    conflict = client.patch(
                        "/transactions/plaid-txn-1/flow",
                        params={
                            "item_id": "item-1",
                            "expected_revision": 0,
                            "operation_id": "00000000-0000-0000-0000-000000000013",
                        },
                        json={"flow_type": "income"},
                    )
                with patch.object(
                    main,
                    "compare_and_set_supabase_flow",
                    side_effect=main.SupabaseFlowValidationError(),
                ):
                    rejected = client.patch(
                        "/transactions/plaid-txn-1/flow",
                        params={
                            "item_id": "item-1",
                            "expected_revision": 0,
                            "operation_id": "00000000-0000-0000-0000-000000000014",
                        },
                        json={"flow_type": "income"},
                    )
        finally:
            main.app.dependency_overrides.pop(main.get_dashboard_user, None)

        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(rejected.status_code, 422)
        self.assertNotIn("matched", rejected.text.lower())
        self.assertNotIn("merchant", rejected.text.lower())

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

        self.assertTrue(all(
            transaction["classification_preview"]["flow_type"] == "transfer"
            for transaction in result
        ))
        self.assertTrue(all(
            not transaction["classification_preview"]["needs_review"]
            for transaction in result
        ))
        self.assertEqual(result[0]["custom_category"], "TRAVEL")
        self.assertNotIn("classification_preview", rows[0])

    def test_dashboard_excludes_matched_card_payment_pair_not_purchases_or_refunds(self):
        result = _summarize_finances([
            {
                "id": "purchase",
                "item_id": "robinhood",
                "account_id": "card",
                "amount": 88.33,
                "date": "2026-12-08",
                "merchant": "Target",
                "plaid_category": "GENERAL_MERCHANDISE",
                "custom_category": None,
                "account_type": "credit",
                "account_subtype": "credit card",
                "pending": False,
            },
            {
                "id": "refund",
                "item_id": "robinhood",
                "account_id": "card",
                "amount": -8.33,
                "date": "2026-12-09",
                "merchant": "Target refund",
                "plaid_category": "GENERAL_MERCHANDISE",
                "custom_category": None,
                "account_type": "credit",
                "account_subtype": "credit card",
                "pending": False,
            },
            {
                "id": "card-payment",
                "item_id": "robinhood",
                "account_id": "card",
                "amount": -75,
                "date": "2026-12-12",
                "merchant": None,
                "plaid_category": "LOAN_PAYMENTS",
                "custom_category": None,
                "account_type": "credit",
                "account_subtype": "credit card",
                "pending": False,
            },
            {
                "id": "bank-payment",
                "item_id": "bank",
                "account_id": "checking",
                "amount": 75,
                "date": "2026-12-12",
                "merchant": "ROBINHOOD PAYMENT",
                "plaid_category": "LOAN_PAYMENTS",
                "custom_category": None,
                "account_type": "depository",
                "account_subtype": "checking",
                "pending": False,
            },
        ])

        self.assertEqual(result["expenses"], 88.33)
        self.assertEqual(result["refunds"], 8.33)
        self.assertEqual(result["net_cash_flow"], -80.0)
        self.assertNotIn(
            "LOAN_PAYMENTS",
            [category["category"] for category in result["categories"]],
        )

    def test_dashboard_excludes_ambiguous_unmatched_payment_from_totals(self):
        result = _summarize_finances([{
            "id": "card-payment",
            "item_id": "robinhood",
            "account_id": "card",
            "amount": -300,
            "date": "2026-12-12",
            "merchant": None,
            "plaid_category": "LOAN_PAYMENTS",
            "custom_category": None,
            "account_type": "credit",
            "account_subtype": "credit card",
            "pending": False,
        }])

        self.assertEqual(result["expenses"], 0.0)
        self.assertEqual(result["refunds"], 0.0)
        self.assertEqual(result["net_cash_flow"], 0.0)
        self.assertEqual(result["categories"], [])

    def test_dashboard_routes_return_service_unavailable_on_supabase_error(self):
        with patch.object(
            main,
            "get_dashboard_data",
            side_effect=DashboardReadError("Supabase unavailable."),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.dashboard_data("2026-12", USER)

        self.assertEqual(raised.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
