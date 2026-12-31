import importlib
import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import httpx
from postgrest import SyncPostgrestClient


USER_ID = "00000000-0000-0000-0000-000000000001"


class Query:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.filters = []
        self.range_filters = []
        self.values = None
        self.limits = None

    def select(self, fields):
        return self

    def update(self, values):
        self.values = values
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def gte(self, field, value):
        self.range_filters.append((field, ">=", value))
        return self

    def lt(self, field, value):
        self.range_filters.append((field, "<", value))
        return self

    def order(self, field, desc=False):
        return self

    def range(self, start, end):
        self.limits = (start, end + 1)
        return self

    def limit(self, value):
        self.limits = (0, value)
        return self

    def execute(self):
        rows = self.client.rows[self.table]
        for field, value in self.filters:
            if field == "plaid_items.environment":
                rows = [row for row in rows if row["environment"] == value]
            else:
                rows = [row for row in rows if row.get(field) == value]
        for field, operator, value in self.range_filters:
            if operator == ">=":
                rows = [row for row in rows if row.get(field) >= value]
            else:
                rows = [row for row in rows if row.get(field) < value]
        if self.limits:
            rows = rows[self.limits[0]:self.limits[1]]
        if self.values:
            for row in rows:
                row.update(self.values)
        return type("Response", (), {"data": rows})()


class Client:
    def __init__(self):
        self.rows = {
            "plaid_items": [
                {"id": "item", "user_id": USER_ID, "environment": "sandbox"},
                {"id": "production-item", "user_id": USER_ID, "environment": "production"},
                {"id": "other-item", "user_id": "other", "environment": "sandbox"},
            ],
            "transactions": [
                {
                    "id": "one", "plaid_transaction_id": "active", "user_id": USER_ID,
                    "item_id": "item", "environment": "sandbox", "merchant": "Shop",
                    "amount": 10, "transaction_date": "2026-12-01",
                    "category": "TRAVEL", "custom_category": None,
                    "plaid_removed": False, "excluded_from_dashboard": False,
                },
                {
                    "id": "two", "plaid_transaction_id": "removed", "user_id": USER_ID,
                    "item_id": "item", "environment": "sandbox", "merchant": "Old shop",
                    "amount": 90, "transaction_date": "2026-11-01",
                    "category": "TRAVEL", "custom_category": "MEDICAL",
                    "plaid_removed": True, "excluded_from_dashboard": False,
                },
                {
                    "id": "three", "plaid_transaction_id": "production", "user_id": USER_ID,
                    "item_id": "production-item", "environment": "production",
                    "merchant": "Other environment", "amount": 200,
                    "transaction_date": "2026-10-01", "category": "TRAVEL",
                    "custom_category": None, "plaid_removed": False,
                    "excluded_from_dashboard": False,
                },
                {
                    "id": "four", "plaid_transaction_id": "other", "user_id": "other",
                    "item_id": "other-item", "environment": "sandbox", "merchant": "Other",
                    "amount": 300, "transaction_date": "2026-09-01", "category": "TRAVEL",
                    "custom_category": None, "plaid_removed": False,
                    "excluded_from_dashboard": False,
                },
            ],
        }

    def table(self, name):
        return Query(self, name)


class SupabaseTombstoneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.stack.enter_context(patch.dict(os.environ, {
            "PLAID_ENV": "sandbox", "DASHBOARD_PLAID_ENV": "sandbox",
            "DASHBOARD_DATA_SOURCE": "supabase", "PLAID_SYNC_TOMBSTONES_ENABLED": "true",
            "PLAID_CLIENT_ID": "synthetic", "PLAID_SECRET": "synthetic",
            "PLAID_SANDBOX_CLIENT_ID": "synthetic", "PLAID_SANDBOX_SECRET": "synthetic",
            "PLAID_DEVELOPMENT_CLIENT_ID": "synthetic", "PLAID_DEVELOPMENT_SECRET": "synthetic",
            "PLAID_PRODUCTION_CLIENT_ID": "synthetic", "PLAID_PRODUCTION_SECRET": "synthetic",
            "SUPABASE_URL": "http://127.0.0.1:9", "SUPABASE_ANON_KEY": "synthetic",
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic", "SUPABASE_USER_ID": USER_ID,
            "PLAID_TOKEN_ENCRYPTION_KEY": "synthetic",
        }))
        cls.stack.enter_context(patch(
            "socket.socket.connect", side_effect=AssertionError("Network is forbidden.")
        ))
        cls.stack.enter_context(patch(
            "socket.socket.connect_ex", side_effect=AssertionError("Network is forbidden.")
        ))
        cls.repository = importlib.import_module("app.dashboard_repository")
        cls.supabase = importlib.import_module("app.supabase_client")

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.client = Client()
        for module in (self.repository, self.supabase):
            self.stack.enter_context(patch.object(module, "PLAID_SYNC_TOMBSTONES_ENABLED", True))
            self.stack.enter_context(patch.object(module, "DASHBOARD_PLAID_ENV", "sandbox"))
            self.stack.enter_context(patch.object(
                module, "get_supabase_user_client", return_value=self.client
            ))

    def test_dashboard_drilldown_recent_and_months_hide_tombstones(self):
        summary = self.repository.get_supabase_dashboard_data(USER_ID, "synthetic")
        self.assertEqual(summary["expenses"], 10)
        self.assertEqual(summary["categories"], [{
            "category": "Travel",
            "income": 0.0,
            "expenses": 10.0,
            "refunds": 0.0,
            "net": 10.0,
            "net_cash_flow": -10.0,
        }])
        self.assertEqual(
            self.repository.get_supabase_transactions_by_category(
                USER_ID, "synthetic", "TRAVEL"
            ),
            [("Shop", 10, "2026-12-01")],
        )
        self.assertEqual(
            self.repository.get_supabase_available_months(USER_ID, "synthetic"), ["2026-12"]
        )
        self.assertEqual(
            [row[0] for row in self.supabase.get_supabase_recent_transactions(USER_ID, "synthetic")],
            ["active"],
        )
        self.assertEqual(
            [
                row["id"]
                for row in self.repository.get_supabase_monthly_transactions(
                    USER_ID, "synthetic", "2026-12"
                )
            ],
            ["active"],
        )
        self.assertEqual(
            [
                row["id"]
                for row in self.repository.get_supabase_monthly_transaction_context(
                    USER_ID, "synthetic", "2026-12"
                )
            ],
            ["active"],
        )
        self.assertEqual(
            self.repository.get_supabase_dashboard_data(
                USER_ID, "synthetic", month="2026-11"
            ),
            {
                "income": 0,
                "expenses": 0,
                "refunds": 0,
                "net_cash_flow": 0,
                "categories": [],
            },
        )

    def test_category_edits_enforce_owner_environment_and_tombstones(self):
        update = self.supabase.update_supabase_transaction_category
        reset = self.supabase.reset_supabase_transaction_category
        self.assertTrue(update(USER_ID, "synthetic", "active", "item", "MEDICAL"))
        self.assertTrue(reset(USER_ID, "synthetic", "active", "item"))
        for transaction_id, item_id in (
            ("removed", "item"),
            ("production", "production-item"),
            ("other", "other-item"),
        ):
            with self.subTest(transaction_id=transaction_id):
                self.assertFalse(update(USER_ID, "synthetic", transaction_id, item_id, "TRAVEL"))
                self.assertFalse(reset(USER_ID, "synthetic", transaction_id, item_id))
        self.assertEqual(self.client.rows["transactions"][1]["custom_category"], "MEDICAL")

    def test_batch_rpc_serializes_postgrest_request_and_surfaces_errors(self):
        requests = []
        status = [200]

        def respond(request):
            requests.append(request)
            if status[0] == 200:
                return httpx.Response(200, json="applied")
            return httpx.Response(409, json={
                "message": "cursor conflict", "code": "P0001",
                "details": None, "hint": None,
            })

        transport = httpx.MockTransport(respond)
        with httpx.Client(transport=transport) as http_client:
            client = SyncPostgrestClient(
                "http://127.0.0.1:9", http_client=http_client, retry_enabled=False
            )
            batch = {
                "added": [], "modified": [],
                "removed": [{"transaction_id": "removed"}], "next_cursor": "next",
            }
            with patch.object(self.supabase, "get_supabase_client", return_value=client):
                self.supabase.apply_supabase_transaction_batch(
                    "batch-id", USER_ID, "item", "sandbox", "previous", batch
                )
                self.assertEqual(requests[0].method, "POST")
                self.assertEqual(requests[0].url.path, "/rpc/apply_plaid_sync_batch")
                self.assertEqual(json.loads(requests[0].content), {
                    "p_batch_id": "batch-id",
                    "p_user_id": USER_ID, "p_item_id": "item",
                    "p_environment": "sandbox", "p_expected_cursor": "previous",
                    "p_next_cursor": "next", "p_added": [], "p_modified": [],
                    "p_removed": [{"transaction_id": "removed"}],
                })
                status[0] = 409
                with self.assertRaises(self.supabase.SupabaseWriteError):
                    self.supabase.apply_supabase_transaction_batch(
                        "batch-id", USER_ID, "item", "sandbox", "previous", batch
                    )

    def test_category_edit_builds_scoped_postgrest_requests(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=[{"id": "item"}])

        with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
            client = SyncPostgrestClient(
                "http://127.0.0.1:9", http_client=http_client, retry_enabled=False
            )
            with patch.object(self.supabase, "get_supabase_user_client", return_value=client):
                self.assertTrue(self.supabase.update_supabase_transaction_category(
                    USER_ID, "synthetic", "active", "item", "TRAVEL"
                ))
            self.assertEqual(requests[0].method, "GET")
            self.assertEqual(requests[0].url.params["environment"], "eq.sandbox")
            self.assertEqual(requests[0].url.params["user_id"], f"eq.{USER_ID}")
            self.assertEqual(requests[0].url.params["id"], "eq.item")
            self.assertEqual(requests[1].method, "PATCH")
            self.assertEqual(requests[1].url.params["user_id"], f"eq.{USER_ID}")
            self.assertEqual(requests[1].url.params["item_id"], "eq.item")
            self.assertEqual(requests[1].url.params["plaid_transaction_id"], "eq.active")
            self.assertEqual(requests[1].url.params["plaid_removed"], "eq.false")
            self.assertEqual(json.loads(requests[1].content), {"custom_category": "TRAVEL"})

    def test_snapshot_rpc_uses_scoped_postgrest_request(self):
        requests = []
        snapshot = {"user_id": USER_ID, "environment": "sandbox", "transactions": []}

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=snapshot)

        with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
            client = SyncPostgrestClient(
                "http://127.0.0.1:9", http_client=http_client, retry_enabled=False
            )
            with patch.object(self.supabase, "get_supabase_client", return_value=client):
                result = self.supabase.get_sqlite_replica_snapshot(USER_ID, "sandbox")
            self.assertEqual(result, snapshot)
            self.assertEqual(requests[0].method, "POST")
            self.assertEqual(requests[0].url.path, "/rpc/get_sqlite_replica_snapshot")
            self.assertEqual(json.loads(requests[0].content), {
                "p_user_id": USER_ID, "p_environment": "sandbox",
            })


if __name__ == "__main__":
    unittest.main()
