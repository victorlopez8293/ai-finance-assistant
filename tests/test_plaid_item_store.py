import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet

from app.plaid_item_store import (
    PlaidItemNotFoundError,
    PlaidItemSelectionRequiredError,
    PlaidItemStoreError,
    PlaidItemStoreNotConfiguredError,
    PlaidItemTokenUnavailableError,
    archive_plaid_item_without_secret,
    get_plaid_item,
    list_plaid_items,
    plaid_item_has_secret,
    store_plaid_item,
)


USER_ID = "00000000-0000-0000-0000-000000000001"
OTHER_USER_ID = "00000000-0000-0000-0000-000000000002"
ITEM_ID = "00000000-0000-0000-0000-000000000003"
ACCESS_TOKEN = "sandbox-access-token"


class FakeQuery:
    def __init__(self, client, table_name):
        self.client = client
        self.table_name = table_name
        self.filters = []

    def select(self, fields):
        self.selected_fields = fields
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def order(self, field, desc=False):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        self.client.queries.append((self.table_name, list(self.filters)))
        rows = self.client.rows.get(self.table_name, [])
        for field, value in self.filters:
            rows = [row for row in rows if row.get(field) == value]
        if hasattr(self, "limit_value"):
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class FakeRpcQuery:
    def __init__(self, client, name, params):
        self.client = client
        self.name = name
        self.params = params

    def execute(self):
        self.client.rpc_call = (self.name, self.params)
        return SimpleNamespace(data=self.client.rpc_response)


class FakeSupabaseClient:
    def __init__(self, rows=None):
        self.rows = rows or {}
        self.queries = []
        self.rpc_call = None
        self.rpc_response = ITEM_ID

    def table(self, name):
        return FakeQuery(self, name)

    def rpc(self, name, params):
        return FakeRpcQuery(self, name, params)


class PlaidItemStoreTests(unittest.TestCase):
    def test_secret_check_is_scoped_to_owner_and_item(self):
        client = FakeSupabaseClient({
            "plaid_item_secrets": [{"user_id": OTHER_USER_ID, "item_id": ITEM_ID}],
        })
        with patch("app.plaid_item_store.get_supabase_client", return_value=client):
            self.assertFalse(plaid_item_has_secret(USER_ID, ITEM_ID))
            self.assertTrue(plaid_item_has_secret(OTHER_USER_ID, ITEM_ID))
        self.assertEqual(
            client.queries[0],
            ("plaid_item_secrets", [("user_id", USER_ID), ("item_id", ITEM_ID)]),
        )

    def test_archive_rpc_is_scoped_and_rejects_invalid_results(self):
        client = FakeSupabaseClient()
        client.rpc_response = "archived"
        with patch("app.plaid_item_store.get_supabase_client", return_value=client):
            self.assertEqual(archive_plaid_item_without_secret(USER_ID, ITEM_ID), "archived")
            self.assertEqual(
                client.rpc_call,
                (
                    "archive_plaid_item_without_secret",
                    {"p_user_id": USER_ID, "p_item_id": ITEM_ID},
                ),
            )
            client.rpc_response = None
            with self.assertRaises(PlaidItemStoreError):
                archive_plaid_item_without_secret(USER_ID, ITEM_ID)

    def test_locally_archived_item_retains_inactive_account_identification(self):
        client = FakeSupabaseClient({
            "plaid_items": [{
                "id": ITEM_ID, "user_id": USER_ID, "status": "archived_local_only",
                "environment": "sandbox",
            }],
            "accounts": [{
                "id": "account", "user_id": USER_ID, "item_id": ITEM_ID,
                "name": "Checking", "mask": "1234", "type": "depository",
                "subtype": "checking", "is_active": False,
            }],
        })
        with patch("app.plaid_item_store.get_supabase_client", return_value=client):
            item = list_plaid_items(USER_ID)[0]
        self.assertEqual(item["account_count"], 0)
        self.assertEqual(item["accounts"][0]["mask"], "1234")

    def test_store_encrypts_token_and_calls_atomic_rpc(self):
        key = Fernet.generate_key()
        client = FakeSupabaseClient()

        with patch("app.plaid_item_store.PLAID_ENV", "sandbox"), patch(
            "app.plaid_item_store.PLAID_TOKEN_ENCRYPTION_KEY",
            key.decode("ascii"),
        ), patch(
            "app.plaid_item_store.get_supabase_client",
            return_value=client,
        ):
            item_id = store_plaid_item(
                USER_ID,
                "plaid-sandbox-item",
                ACCESS_TOKEN,
            )

        self.assertEqual(item_id, ITEM_ID)
        self.assertEqual(
            client.rpc_call[0],
            "store_plaid_item_with_secret_v2",
        )
        params = client.rpc_call[1]
        self.assertEqual(params["p_user_id"], USER_ID)
        self.assertEqual(params["p_plaid_item_id"], "plaid-sandbox-item")
        self.assertEqual(params["p_environment"], "sandbox")
        self.assertIsNone(params["p_institution_id"])
        self.assertIsNone(params["p_institution_name"])
        self.assertEqual(params["p_status"], "active")
        self.assertEqual(params["p_key_version"], 1)
        ciphertext = params["p_access_token_ciphertext"]
        self.assertNotEqual(ciphertext, ACCESS_TOKEN)
        self.assertEqual(
            Fernet(key).decrypt(ciphertext.encode("ascii")).decode("utf-8"),
            ACCESS_TOKEN,
        )

    def test_store_fails_closed_when_encryption_key_is_missing(self):
        with patch("app.plaid_item_store.PLAID_TOKEN_ENCRYPTION_KEY", ""):
            with self.assertRaisesRegex(
                PlaidItemStoreNotConfiguredError,
                "PLAID_TOKEN_ENCRYPTION_KEY is not configured",
            ):
                store_plaid_item(USER_ID, "plaid-sandbox-item", ACCESS_TOKEN)

    def test_get_item_decrypts_secret_for_owned_item(self):
        key = Fernet.generate_key()
        ciphertext = Fernet(key).encrypt(ACCESS_TOKEN.encode("utf-8")).decode("ascii")
        client = FakeSupabaseClient(
            {
                "plaid_items": [
                    {
                        "id": ITEM_ID,
                        "user_id": USER_ID,
                        "plaid_item_id": "plaid-sandbox-item",
                        "environment": "sandbox",
                        "status": "active",
                        "sync_cursor": "persisted-cursor",
                    }
                ],
                "plaid_item_secrets": [
                    {
                        "item_id": ITEM_ID,
                        "user_id": USER_ID,
                        "access_token_ciphertext": ciphertext,
                        "key_version": 1,
                    }
                ],
            }
        )

        with patch("app.plaid_item_store.PLAID_ENV", "sandbox"), patch(
            "app.plaid_item_store.PLAID_TOKEN_ENCRYPTION_KEY",
            key.decode("ascii"),
        ), patch(
            "app.plaid_item_store.get_supabase_client",
            return_value=client,
        ):
            item = get_plaid_item(USER_ID, ITEM_ID)

        self.assertEqual(item["access_token"], ACCESS_TOKEN)
        self.assertEqual(item["sync_cursor"], "persisted-cursor")
        self.assertEqual(
            client.queries,
            [
                (
                    "plaid_items",
                    [("user_id", USER_ID)],
                ),
                (
                    "accounts",
                    [
                        ("user_id", USER_ID),
                        ("item_id", ITEM_ID),
                    ],
                ),
                (
                    "plaid_item_secrets",
                    [
                        ("item_id", ITEM_ID),
                        ("user_id", USER_ID),
                    ],
                ),
            ],
        )

    def test_item_lookup_does_not_find_another_users_item(self):
        client = FakeSupabaseClient(
            {
                "plaid_items": [
                    {
                        "id": ITEM_ID,
                        "user_id": USER_ID,
                        "environment": "sandbox",
                        "status": "active",
                    }
                ],
            }
        )

        with patch("app.plaid_item_store.PLAID_ENV", "sandbox"), patch(
            "app.plaid_item_store.get_supabase_client",
            return_value=client,
        ):
            with self.assertRaises(PlaidItemNotFoundError):
                get_plaid_item(OTHER_USER_ID, ITEM_ID)

        self.assertEqual(len(client.queries), 1)

    def test_implicit_lookup_requires_selection_when_multiple_items_exist(self):
        client = FakeSupabaseClient(
            {
                "plaid_items": [
                    {
                        "id": ITEM_ID,
                        "user_id": USER_ID,
                        "environment": "sandbox",
                        "status": "active",
                    },
                    {
                        "id": "00000000-0000-0000-0000-000000000004",
                        "user_id": USER_ID,
                        "environment": "sandbox",
                        "status": "active",
                    },
                ],
            }
        )

        with patch("app.plaid_item_store.PLAID_ENV", "sandbox"), patch(
            "app.plaid_item_store.get_supabase_client",
            return_value=client,
        ):
            with self.assertRaises(PlaidItemSelectionRequiredError):
                get_plaid_item(USER_ID)

        self.assertEqual(len(client.queries), 3)

    def test_item_without_persisted_secret_requires_reconnection(self):
        client = FakeSupabaseClient(
            {
                "plaid_items": [
                    {
                        "id": ITEM_ID,
                        "user_id": USER_ID,
                        "environment": "sandbox",
                        "status": "active",
                    }
                ],
                "plaid_item_secrets": [],
            }
        )

        with patch("app.plaid_item_store.PLAID_ENV", "sandbox"), patch(
            "app.plaid_item_store.get_supabase_client",
            return_value=client,
        ):
            with self.assertRaises(PlaidItemTokenUnavailableError):
                get_plaid_item(USER_ID, ITEM_ID)

    def test_list_items_returns_all_environments_for_current_user(self):
        client = FakeSupabaseClient(
            {
                "plaid_items": [
                    {
                        "id": ITEM_ID,
                        "user_id": USER_ID,
                        "environment": "sandbox",
                        "status": "active",
                    },
                    {
                        "id": "00000000-0000-0000-0000-000000000004",
                        "user_id": USER_ID,
                        "environment": "production",
                        "status": "active",
                    },
                    {
                        "id": "00000000-0000-0000-0000-000000000005",
                        "user_id": OTHER_USER_ID,
                        "environment": "sandbox",
                        "status": "active",
                    },
                ]
            }
        )

        with patch("app.plaid_item_store.PLAID_ENV", "sandbox"), patch(
            "app.plaid_item_store.get_supabase_client",
            return_value=client,
        ):
            items = list_plaid_items(USER_ID)

        self.assertEqual(
            [item["id"] for item in items],
            [
                ITEM_ID,
                "00000000-0000-0000-0000-000000000004",
            ],
        )

    def test_list_accounts_is_owner_scoped_and_masks_account_numbers(self):
        disconnected_id = "00000000-0000-0000-0000-000000000004"
        client = FakeSupabaseClient({
            "plaid_items": [
                {"id": ITEM_ID, "user_id": USER_ID, "environment": "production", "status": "active"},
                {"id": disconnected_id, "user_id": USER_ID, "environment": "production", "status": "disconnected"},
            ],
            "accounts": [
                {"id": "checking", "user_id": USER_ID, "item_id": ITEM_ID,
                 "plaid_account_id": "plaid-checking", "name": "Checking",
                 "official_name": "Everyday Checking", "mask": "1234", "type": "depository",
                 "subtype": "checking", "is_active": True},
                {"id": "savings", "user_id": USER_ID, "item_id": ITEM_ID,
                 "plaid_account_id": "plaid-savings", "name": "Savings",
                 "mask": "123456789", "type": "depository",
                 "subtype": "savings", "is_active": True},
                {"id": "old", "user_id": USER_ID, "item_id": disconnected_id,
                 "name": "Old", "mask": "9876", "type": "depository",
                 "subtype": "checking", "is_active": False},
                {"id": "other", "user_id": OTHER_USER_ID, "item_id": ITEM_ID,
                 "name": "Other", "mask": "0000", "is_active": True},
            ],
        })
        with patch("app.plaid_item_store.get_supabase_client", return_value=client):
            items = list_plaid_items(USER_ID)

        self.assertEqual(items[0]["account_count"], 2)
        self.assertEqual([a["id"] for a in items[0]["accounts"]], ["checking", "savings"])
        self.assertEqual(
            items[0]["accounts"][0]["plaid_account_id"],
            "plaid-checking",
        )
        self.assertEqual(
            items[0]["accounts"][0]["official_name"],
            "Everyday Checking",
        )
        self.assertEqual(items[0]["accounts"][0]["mask"], "1234")
        self.assertIsNone(items[0]["accounts"][1]["mask"])
        self.assertEqual(items[1]["account_count"], 0)
        self.assertEqual(items[1]["accounts"][0]["mask"], "9876")


if __name__ == "__main__":
    unittest.main()
