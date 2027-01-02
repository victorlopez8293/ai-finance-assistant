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
    upsert_supabase_account,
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

    def test_simple_transactions_uses_atomic_supabase_batch(self):
        events = []
        account_setup = self._patch_account_setup()
        with account_setup[0], account_setup[1], patch.object(
            main,
            "_get_user_plaid_item",
            return_value={
                "id": ITEM_ID,
                "access_token": "sandbox-access-token",
                "environment": "sandbox",
                "sync_cursor": "cursor-start",
            },
        ):
            with patch.object(
                main,
                "get_transactions",
                return_value={
                    "has_more": False,
                    "next_cursor": "cursor-end",
                    "modified": [],
                    "removed": [],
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
                            "pending": False,
                        }
                    ]
                },
            ), patch.object(main, "find_pending_supabase_recovery", return_value=None), patch.object(
                main,
                "prepare_supabase_recovery",
                side_effect=lambda *args: events.append(("prepared", args)) or "prepared",
            ), patch.object(
                main,
                "apply_supabase_recovery",
                side_effect=lambda *args: events.append(("applied", args)),
            ):
                result = main.simple_transactions(item_id=ITEM_ID, user=USER)

        self.assertEqual(len(result), 1)
        self.assertEqual([event[0] for event in events], ["prepared", "applied"])
        self.assertEqual(events[0][1][0:3], (USER, ITEM_ID, "sandbox"))
        self.assertEqual(events[0][1][4], "cursor-start")
        self.assertEqual(events[0][1][5]["next_cursor"], "cursor-end")

    def test_supabase_failure_is_reported_without_direct_sqlite_write(self):
        account_setup = self._patch_account_setup()
        with account_setup[0], account_setup[1], patch.object(
            main,
            "_get_user_plaid_item",
            return_value={
                "id": ITEM_ID,
                "access_token": "sandbox-access-token",
                "environment": "sandbox",
                "sync_cursor": "cursor-start",
            },
        ):
            with patch.object(
                main,
                "get_transactions",
                return_value={
                    "has_more": False,
                    "next_cursor": "cursor-end",
                    "modified": [],
                    "removed": [],
                    "added": [
                        {
                            "transaction_id": "plaid-transaction-id",
                            "account_id": "plaid-account-id",
                            "amount": 12.5,
                            "date": "2026-12-01",
                            "account_id": "plaid-account-id",
                            "pending": False,
                        }
                    ]
                },
            ), patch.object(
                main, "find_pending_supabase_recovery", return_value=None
            ), patch.object(
                main,
                "prepare_supabase_recovery",
                return_value="prepared",
            ), patch.object(
                main,
                "apply_supabase_recovery",
                side_effect=SupabaseWriteError("Synthetic Supabase failure."),
            ):
                with self.assertRaises(HTTPException) as raised:
                    main.simple_transactions(item_id=ITEM_ID, user=USER)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("could not be committed", raised.exception.detail)

    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://example.com/webhook/plaid")
    def test_create_link_token_uses_authenticated_user_id(self):
        with patch.object(
            main,
            "create_link_token",
            return_value={"link_token": "short-lived-link-token"},
        ) as create_token:
            response = main.link_token(USER)

        self.assertEqual(response, {"link_token": "short-lived-link-token"})
        create_token.assert_called_once_with(USER_ID, "sandbox", "https://example.com/webhook/plaid")

    def test_plaid_link_and_item_routes_require_authentication(self):
        client = TestClient(main.app)
        with patch.object(main, "create_link_token") as create_token, patch.object(
            main,
            "list_plaid_items",
        ) as list_items, patch.object(
            main,
            "remove_item",
        ) as remove_item, patch.object(
            main,
            "simple_transactions",
        ) as import_transactions:
            link_response = client.get("/create-link-token")
            items_response = client.get("/plaid-items")
            sync_response = client.post(f"/plaid-items/{ITEM_ID}/sync")
            disconnect_response = client.delete(f"/plaid-items/{ITEM_ID}")
            archive_response = client.post(
                f"/plaid-items/{ITEM_ID}/archive-local",
                json={"confirm_local_only": True},
            )

        self.assertEqual(link_response.status_code, 401)
        self.assertEqual(items_response.status_code, 401)
        self.assertEqual(sync_response.status_code, 401)
        self.assertEqual(disconnect_response.status_code, 401)
        self.assertEqual(archive_response.status_code, 401)
        create_token.assert_not_called()
        list_items.assert_not_called()
        remove_item.assert_not_called()
        import_transactions.assert_not_called()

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
                        "account_count": 1,
                        "accounts": [
                            {"id": ACCOUNT_ID, "name": "Checking", "mask": "1234",
                             "type": "depository", "subtype": "checking"}
                        ],
                        "last_successful_sync_at": None,
                        "created_at": "2026-12-14T20:00:00+00:00",
                    }
                ],
            ), patch.object(main, "get_institution_logo", return_value="logo-data"):
                response = client.get("/plaid-items")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["item_id"], ITEM_ID)
        self.assertEqual(response.json()[0]["account_count"], 1)
        self.assertEqual(response.json()[0]["accounts"][0]["mask"], "1234")
        self.assertEqual(response.json()[0]["institution_logo"], "logo-data")
        self.assertNotIn("access_token", response.text)
        self.assertNotIn("must-not-be-returned", response.text)
        self.assertNotIn("plaid_item_id", response.json()[0])

    def test_plaid_item_list_uses_fallback_when_logo_lookup_fails(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        item = {
            "id": ITEM_ID, "institution_id": "ins_test",
            "institution_name": "Sandbox Bank", "status": "active",
            "environment": "sandbox", "created_at": "2026-12-14T20:00:00+00:00",
        }
        try:
            with patch.object(main, "list_plaid_items", return_value=[item]), patch.object(
                main, "get_institution_logo", side_effect=TimeoutError,
            ), self.assertLogs("app.main", level="WARNING"):
                response = client.get("/plaid-items")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()[0]["institution_logo"])

    def test_item_list_only_offers_local_archive_for_missing_secret(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        missing_id = "00000000-0000-0000-0000-000000000004"
        token_id = "00000000-0000-0000-0000-000000000005"
        items = [
            {"id": missing_id, "status": "reauth_required"},
            {"id": token_id, "status": "reauth_required"},
            {"id": ITEM_ID, "status": "active"},
        ]
        for item in items:
            item.update({
                "institution_id": "ins_test",
                "institution_name": "Test Bank",
                "environment": "sandbox",
                "created_at": "2026-12-14T20:00:00+00:00",
            })
        try:
            with patch.object(main, "list_plaid_items", return_value=items), patch.object(
                main, "plaid_item_has_secret",
                side_effect=lambda user_id, item_id: item_id == token_id,
            ) as has_secret, patch.object(
                main, "get_institution_logo", return_value=None,
            ):
                response = client.get("/plaid-items")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["can_archive_locally"] for item in response.json()],
            [True, False, False],
        )
        self.assertEqual(
            has_secret.call_args_list,
            [
                unittest.mock.call(USER_ID, missing_id),
                unittest.mock.call(USER_ID, token_id),
            ],
        )

    def test_local_archive_requires_explicit_boolean_confirmation(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        try:
            with patch.object(main, "archive_plaid_item_without_secret") as archive:
                missing = client.post(f"/plaid-items/{ITEM_ID}/archive-local", json={})
                rejected = client.post(
                    f"/plaid-items/{ITEM_ID}/archive-local",
                    json={"confirm_local_only": False},
                )
                invalid = client.post(
                    f"/plaid-items/{ITEM_ID}/archive-local",
                    json={"confirm_local_only": "true"},
                )
                invalid_item = client.post(
                    "/plaid-items/not-a-uuid/archive-local",
                    json={"confirm_local_only": True},
                )
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(missing.status_code, 422)
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid_item.status_code, 422)
        archive.assert_not_called()

    def test_local_archive_targets_selected_item_and_is_idempotent(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        other_item = "00000000-0000-0000-0000-000000000004"
        try:
            with patch.object(
                main, "archive_plaid_item_without_secret",
                side_effect=["archived", "archived", "already_archived"],
            ) as archive, patch.object(main, "remove_item") as remove:
                responses = [
                    client.post(
                        f"/plaid-items/{item_id}/archive-local",
                        json={"confirm_local_only": True},
                    )
                    for item_id in (ITEM_ID, other_item, ITEM_ID)
                ]
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual([response.status_code for response in responses], [200, 200, 200])
        self.assertEqual(
            [response.json()["already_archived"] for response in responses],
            [False, False, True],
        )
        self.assertTrue(all(
            response.json()["plaid_revocation_verified"] is False
            for response in responses
        ))
        self.assertEqual(
            archive.call_args_list,
            [
                unittest.mock.call(USER_ID, ITEM_ID),
                unittest.mock.call(USER_ID, other_item),
                unittest.mock.call(USER_ID, ITEM_ID),
            ],
        )
        remove.assert_not_called()

    def test_local_archive_rejects_protected_or_unowned_items(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        try:
            for result, status in (
                ("token_present", 409),
                ("not_eligible", 409),
                ("not_found", 404),
                ("unexpected", 503),
            ):
                with self.subTest(result=result), patch.object(
                    main, "archive_plaid_item_without_secret", return_value=result,
                ):
                    response = client.post(
                        f"/plaid-items/{ITEM_ID}/archive-local",
                        json={"confirm_local_only": True},
                    )
                    self.assertEqual(response.status_code, status)
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

    @patch("app.main.PLAID_ENV", "sandbox")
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
                "get_item_metadata",
                return_value={
                    "institution_id": "ins_test",
                    "institution_name": "Sandbox Bank",
                },
            ), patch.object(
                main,
                "get_accounts",
                return_value={"accounts": []},
            ), patch.object(
                main,
                "get_supabase_active_accounts",
                return_value=[],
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
            "ins_test",
            "Sandbox Bank",
        )

    @patch("app.main.PLAID_ENV", "sandbox")
    def test_duplicate_account_connection_is_revoked_and_not_stored(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        existing_item_id = "00000000-0000-0000-0000-000000000004"
        plaid_item_id = "new-plaid-item-id"
        accounts = {
            "accounts": [
                {
                    "account_id": "new-account",
                    "name": "Regions LifeGreen Checking",
                    "official_name": "Regions LifeGreen Checking",
                    "mask": "5450",
                    "type": "depository",
                    "subtype": "checking",
                }
            ]
        }
        existing = [
            {
                "item_id": existing_item_id,
                "persistent_account_id": None,
                "name": "Regions LifeGreen Checking",
                "official_name": "Regions LifeGreen Checking",
                "mask": "5450",
                "type": "depository",
                "subtype": "checking",
                "plaid_items": {
                    "plaid_item_id": "existing-plaid-item-id",
                    "institution_id": "ins_regions",
                    "institution_name": "Regions Bank",
                },
            }
        ]
        try:
            with patch.object(
                main,
                "exchange_public_token",
                return_value={
                    "access_token": "temporary-access-token",
                    "item_id": plaid_item_id,
                },
            ), patch.object(
                main,
                "get_item_metadata",
                return_value={
                    "institution_id": "ins_regions",
                    "institution_name": "Regions Bank",
                },
            ), patch.object(
                main,
                "get_accounts",
                return_value=accounts,
            ), patch.object(
                main,
                "get_supabase_active_accounts",
                return_value=existing,
            ) as find_existing, patch.object(
                main,
                "remove_item",
            ) as revoke, patch.object(
                main,
                "store_plaid_item",
            ) as store_item:
                response = client.post(
                    "/exchange-public-token",
                    json={"public_token": "temporary-public-token"},
                )
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json(),
            {
                "detail": (
                    "Regions Bank is already connected. Sync or reconnect "
                    "the existing institution instead."
                ),
                "existing_item_id": existing_item_id,
            },
        )
        find_existing.assert_called_once_with(
            USER_ID,
            "sandbox",
        )
        revoke.assert_called_once_with("temporary-access-token", "sandbox")
        store_item.assert_not_called()

    def test_disconnect_uses_owned_item_environment_and_preserves_history(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        item = {
            "id": ITEM_ID,
            "access_token": "production-access-token",
            "environment": "production",
            "status": "active",
        }
        try:
            with patch.object(
                main,
                "get_plaid_item",
                return_value=item,
            ), patch.object(
                main,
                "remove_item",
            ) as revoke, patch.object(
                main,
                "finalize_plaid_item_disconnect",
            ) as finalize:
                response = client.delete(f"/plaid-items/{ITEM_ID}")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(
            response.json(),
            {"item_id": ITEM_ID, "status": "disconnected"},
        )
        revoke.assert_called_once_with("production-access-token", "production")
        finalize.assert_called_once_with(USER_ID, ITEM_ID)

    def test_authenticated_sync_route_returns_import_count(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: USER
        try:
            with patch.object(
                main,
                "simple_transactions",
                return_value=[{"merchant": "Shop", "amount": 5, "date": "2026-12-01"}],
            ) as importer:
                response = client.post(f"/plaid-items/{ITEM_ID}/sync")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["imported_count"], 1)
        importer.assert_called_once_with(item_id=ITEM_ID, user=USER)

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

    def test_supabase_account_persists_environment_and_stable_account_id(self):
        query = SupabaseQuery()
        client = SupabaseClient(query)
        account = {
            "account_id": "plaid-account-id",
            "name": "Checking",
            "official_name": "Checking account",
            "mask": "1234",
            "type": "depository",
            "subtype": "checking",
            "persistent_account_id": "stable-account-id",
            "balances": {"iso_currency_code": "USD"},
        }

        with patch(
            "app.supabase_client.get_supabase_client",
            return_value=client,
        ):
            account_id = upsert_supabase_account(
                USER_ID,
                ITEM_ID,
                account,
                "production",
            )

        self.assertEqual(account_id, "supabase-transaction-id")
        self.assertEqual(
            query.payload["environment"],
            "production",
        )
        self.assertEqual(
            query.payload["persistent_account_id"],
            "stable-account-id",
        )
        self.assertEqual(query.conflict, "item_id,plaid_account_id")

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
