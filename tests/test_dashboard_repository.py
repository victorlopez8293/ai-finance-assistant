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
    get_available_months,
    get_dashboard_data,
    get_recent_transactions,
    get_supabase_available_months,
    get_supabase_dashboard_data,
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
                )
            ],
        )

    def test_repository_returns_supabase_rows(self):
        supabase_rows = [("Supabase merchant", 8.25, "2026-12-11")]
        with patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            return_value=supabase_rows,
        ):
            result = get_recent_transactions(USER)

        self.assertEqual(result, supabase_rows)

    def test_repository_does_not_fall_back_on_supabase_read_error(self):
        with patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            side_effect=SupabaseReadError("Supabase read failed."),
        ):
            with self.assertLogs("app.dashboard_repository", level="ERROR"):
                with self.assertRaises(DashboardReadError):
                    get_recent_transactions(USER)

    def test_repository_reports_when_supabase_is_not_configured(self):
        with patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            side_effect=SupabaseNotConfiguredError("Not configured."),
        ):
            with self.assertLogs("app.dashboard_repository", level="ERROR"):
                with self.assertRaises(DashboardReadError):
                    get_recent_transactions(USER)

    def test_repository_does_not_fallback_for_empty_supabase_result(self):
        with patch(
            "app.dashboard_repository.get_supabase_recent_transactions",
            return_value=[],
        ):
            self.assertEqual(get_recent_transactions(USER), [])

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
                ("plaid_items.environment", "production"),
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
                ("plaid_items.environment", "production"),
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
                }
            ],
        )
        self.assertEqual(
            result[0]["category"],
            result[0]["custom_category"],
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
