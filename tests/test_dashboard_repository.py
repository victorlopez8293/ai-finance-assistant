import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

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

    def select(self, fields):
        self.selected_fields = fields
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
    def test_supabase_read_is_scoped_ordered_and_limited(self):
        query = RecentTransactionsQuery(
            rows=[
                {
                    "merchant": "Market",
                    "amount": Decimal("12.34"),
                    "transaction_date": "2026-12-10",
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
            "merchant,amount,transaction_date,"
            "plaid_items!transactions_item_owner_fk!inner(environment)",
        )
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("plaid_items.environment", "production"),
            ],
        )
        self.assertEqual(query.ordering, [("transaction_date", True)])
        self.assertEqual(query.row_limit, 10)
        self.assertEqual(result, [("Market", 12.34, "2026-12-10")])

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
            "app.dashboard_repository.get_sqlite_dashboard_data",
            return_value=[("FOOD", 2.0)],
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
                [("FOOD", 2.0)],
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

        self.assertEqual(result, [("FOOD", 20.0), ("TRAVEL", 5.0)])
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("plaid_items.environment", "sandbox"),
            ],
        )
        self.assertEqual(
            query.date_filters,
            [
                ("gte", "transaction_date", "2026-12-01"),
                ("lt", "transaction_date", "2027-01-01"),
            ],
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

        self.assertEqual(result, [])
        self.assertEqual(query.range_calls, [])

    def test_category_transactions_filter_and_order_rows(self):
        query = RecentTransactionsQuery(
            rows=[
                {
                    "merchant": "Market",
                    "amount": Decimal("12.34"),
                    "transaction_date": "2026-12-10",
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
                ("category", "FOOD"),
            ],
        )
        self.assertEqual(
            query.ordering,
            [("transaction_date", True), ("id", False)],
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

        self.assertEqual(result, [("FOOD", 12.34)])
        self.assertEqual(
            query.filters,
            [
                ("user_id", USER_ID),
                ("plaid_items.environment", "production"),
            ],
        )
        self.assertEqual(query.range_calls, [(0, 999)])

    def test_recent_transactions_route_preserves_response_shape(self):
        rows = [("Market", 12.34, "2026-12-10")]
        with patch.object(main, "get_recent_transactions", return_value=rows):
            result = main.recent_transactions(USER)

        self.assertEqual(
            result,
            [{"merchant": "Market", "amount": 12.34, "date": "2026-12-10"}],
        )
        self.assertEqual(set(result[0]), {"merchant", "amount", "date"})

    def test_dashboard_and_category_routes_preserve_response_shapes(self):
        with patch.object(
            main,
            "get_dashboard_data",
            return_value=[("FOOD", 12.345)],
        ), patch.object(
            main,
            "get_transactions_by_category",
            return_value=[("Market", 12.34, "2026-12-10")],
        ):
            self.assertEqual(
                main.dashboard_data("2026-12", USER),
                [{"category": "FOOD", "amount": 12.35}],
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
