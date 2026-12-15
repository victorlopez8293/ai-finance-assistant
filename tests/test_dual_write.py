import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

import app.main as main
from app.auth import AuthenticatedUser
from app.supabase_client import (
    SupabaseConnectionError,
    SupabaseWriteError,
    check_supabase_connection,
    upsert_supabase_transaction,
)


USER_ID = "00000000-0000-0000-0000-000000000001"
ITEM_ID = "00000000-0000-0000-0000-000000000002"
ACCOUNT_ID = "00000000-0000-0000-0000-000000000003"
USER = AuthenticatedUser(USER_ID, "verified-user-token")


class SupabaseQuery:
    def __init__(self, response_data=None):
        self.response_data = (
            [{"id": "supabase-transaction-id"}]
            if response_data is None
            else response_data
        )
        self.payload = None
        self.conflict = None
        self.selected_fields = None
        self.filters = []
        self.limit_value = None
        self.execute_error = None

    def upsert(self, payload, on_conflict):
        self.payload = payload
        self.conflict = on_conflict
        return self

    def select(self, fields):
        self.selected_fields = fields
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        if self.execute_error:
            raise self.execute_error
        return SimpleNamespace(data=self.response_data)


class SupabaseClient:
    def __init__(self, query):
        self.query = query
        self.table_name = None

    def table(self, name):
        self.table_name = name
        return self.query


class DualWriteTests(unittest.TestCase):
    def _patch_account_setup(self):
        return (
            patch.object(
                main,
                "get_accounts",
                return_value={
                    "accounts": [
                        {
                            "account_id": "plaid-account-id",
                            "name": "Sandbox Checking",
                            "type": "depository",
                        }
                    ]
                },
            ),
            patch.object(
                main,
                "upsert_supabase_account",
                return_value=ACCOUNT_ID,
            ),
        )

    def test_simple_transactions_writes_sqlite_before_supabase(self):
        events = []
        account_setup = self._patch_account_setup()
        with account_setup[0], account_setup[1], patch.object(
            main,
            "_get_user_plaid_item",
            return_value={
                "id": ITEM_ID,
                "access_token": "sandbox-access-token",
                "environment": "sandbox",
            },
        ):
            with patch.object(
                main,
                "get_transactions",
                return_value={
                    "added": [
                        {
                            "transaction_id": "plaid-transaction-id",
                            "account_id": "plaid-account-id",
                            "merchant_name": "Sandbox Store",
                            "amount": 12.5,
                            "date": "2026-12-01",
                            "personal_finance_category": {
                                "primary": "GENERAL_MERCHANDISE"
                            },
                        }
                    ]
                },
            ), patch.object(
                main,
                "save_transaction",
                side_effect=lambda *args, **kwargs: events.append(
                    ("sqlite", args, kwargs)
                ),
            ), patch.object(
                main,
                "upsert_supabase_transaction",
                side_effect=lambda *args: events.append(("supabase", args)),
            ):
                result = main.simple_transactions(item_id=ITEM_ID, user=USER)

        self.assertEqual(len(result), 1)
        self.assertEqual([event[0] for event in events], ["sqlite", "supabase"])
        self.assertEqual(
            events[0][2],
            {"environment": "sandbox", "item_id": ITEM_ID},
        )
        self.assertEqual(events[1][1][0:3], (USER_ID, ITEM_ID, ACCOUNT_ID))

    def test_supabase_failure_is_reported_after_sqlite_write(self):
        save_transaction = unittest.mock.Mock()
        account_setup = self._patch_account_setup()
        with account_setup[0], account_setup[1], patch.object(
            main,
            "_get_user_plaid_item",
            return_value={
                "id": ITEM_ID,
                "access_token": "sandbox-access-token",
                "environment": "sandbox",
            },
        ):
            with patch.object(
                main,
                "get_transactions",
                return_value={
                    "added": [
                        {
                            "transaction_id": "plaid-transaction-id",
                            "account_id": "plaid-account-id",
                            "amount": 12.5,
                            "date": "2026-12-01",
                        }
                    ]
                },
            ), patch.object(
                main,
                "save_transaction",
                save_transaction,
            ), patch.object(
                main,
                "upsert_supabase_transaction",
                side_effect=SupabaseWriteError("Supabase transaction upsert failed."),
            ):
                with self.assertRaises(HTTPException) as raised:
                    main.simple_transactions(item_id=ITEM_ID, user=USER)

        self.assertEqual(save_transaction.call_count, 1)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("saved to SQLite", raised.exception.detail)

    def test_create_link_token_uses_authenticated_user_id(self):
        with patch.object(
            main,
            "create_link_token",
            return_value={"link_token": "short-lived-link-token"},
        ) as create_token:
            response = main.link_token(USER)

        self.assertEqual(response, {"link_token": "short-lived-link-token"})
        create_token.assert_called_once_with(USER_ID, "sandbox")

    def test_plaid_link_and_item_routes_require_authentication(self):
        client = TestClient(main.app)
        with patch.object(main, "create_link_token") as create_token, patch.object(
            main,
            "list_plaid_items",
        ) as list_items:
            link_response = client.get("/create-link-token")
            items_response = client.get("/plaid-items")

        self.assertEqual(link_response.status_code, 401)
        self.assertEqual(items_response.status_code, 401)
        create_token.assert_not_called()
        list_items.assert_not_called()

    def test_plaid_item_list_excludes_token_and_plaid_item_secrets(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        try:
            with patch.object(
                main,
                "list_plaid_items",
                return_value=[
                    {
                        "id": ITEM_ID,
                        "plaid_item_id": "internal-plaid-item-id",
                        "access_token": "must-not-be-returned",
                        "institution_id": "ins_test",
                        "institution_name": "Sandbox Bank",
                        "status": "active",
                        "environment": "sandbox",
                        "last_successful_sync_at": None,
                        "created_at": "2026-12-14T20:00:00+00:00",
                    }
                ],
            ):
                response = client.get("/plaid-items")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["item_id"], ITEM_ID)
        self.assertNotIn("access_token", response.text)
        self.assertNotIn("must-not-be-returned", response.text)
        self.assertNotIn("plaid_item_id", response.json()[0])

    def test_public_token_exchange_stores_item_without_returning_access_token(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        try:
            with patch.object(
                main,
                "exchange_public_token",
                return_value={
                    "access_token": "sandbox-access-token",
                    "item_id": "plaid-sandbox-item",
                },
            ), patch.object(
                main,
                "store_plaid_item",
                return_value=ITEM_ID,
            ) as store_item, patch.object(
                main,
                "_ensure_supabase_item_accounts",
            ):
                response = client.post(
                    "/exchange-public-token",
                    json={"public_token": "short-lived-public-token"},
                )
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"item_id": ITEM_ID, "status": "active"},
        )
        self.assertNotIn("access_token", response.json())
        store_item.assert_called_once_with(
            USER_ID,
            "plaid-sandbox-item",
            "sandbox-access-token",
            "sandbox",
        )

    def test_supabase_transaction_uses_item_plaid_id_conflict_key(self):
        query = SupabaseQuery()
        client = SupabaseClient(query)
        transaction = {
            "transaction_id": "plaid-transaction-id",
            "merchant_name": "Sandbox Store",
            "amount": 12.5,
            "date": "2026-12-01",
            "iso_currency_code": "USD",
            "personal_finance_category": {"primary": "GENERAL_MERCHANDISE"},
            "pending": False,
        }

        with patch(
            "app.supabase_client.get_supabase_client",
            return_value=client,
        ):
            upsert_supabase_transaction(
                USER_ID,
                ITEM_ID,
                ACCOUNT_ID,
                transaction,
            )

        self.assertEqual(client.table_name, "transactions")
        self.assertEqual(query.conflict, "item_id,plaid_transaction_id")
        self.assertEqual(
            query.payload,
            {
                "user_id": USER_ID,
                "item_id": ITEM_ID,
                "account_id": ACCOUNT_ID,
                "plaid_transaction_id": "plaid-transaction-id",
                "merchant": "Sandbox Store",
                "amount": 12.5,
                "currency_code": "USD",
                "transaction_date": "2026-12-01",
                "category": "GENERAL_MERCHANDISE",
                "pending": False,
            },
        )

    def test_connection_check_accepts_empty_profile_result(self):
        query = SupabaseQuery(response_data=[])
        client = SupabaseClient(query)

        with patch(
            "app.supabase_client.get_supabase_client",
            return_value=client,
        ), patch(
            "app.supabase_client.get_supabase_user_id",
            return_value=USER_ID,
        ):
            check_supabase_connection()

        self.assertEqual(client.table_name, "profiles")
        self.assertEqual(query.selected_fields, "user_id")
        self.assertEqual(query.filters, [("user_id", USER_ID)])
        self.assertEqual(query.limit_value, 1)

    def test_connection_check_wraps_postgrest_errors(self):
        query = SupabaseQuery()
        query.execute_error = APIError({
            "code": "PGRST301",
            "message": "Authentication failed.",
        })
        client = SupabaseClient(query)

        with patch(
            "app.supabase_client.get_supabase_client",
            return_value=client,
        ), patch(
            "app.supabase_client.get_supabase_user_id",
            return_value=USER_ID,
        ):
            with self.assertRaises(SupabaseConnectionError) as raised:
                check_supabase_connection()

        self.assertEqual(
            str(raised.exception),
            "Supabase connection check failed.",
        )
        self.assertIsInstance(raised.exception.__cause__, APIError)


if __name__ == "__main__":
    unittest.main()
