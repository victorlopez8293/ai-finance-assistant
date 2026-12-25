import importlib
import inspect
import json
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import uuid4

from plaid.exceptions import ApiException

USER_ID = "synthetic-user"
ITEM_ID = "synthetic-item"
ACCOUNT_ID = "synthetic-account"
ACCESS_TOKEN = "synthetic-access-token"
FLOW_OVERRIDE_MIGRATION = (
    Path(__file__).resolve().parent.parent
    / "supabase"
    / "migrations"
    / "20261225163500_transaction_flow_overrides.sql"
)


def transaction(transaction_id, amount=10, pending=False, **extra):
    return {
        "transaction_id": transaction_id,
        "account_id": ACCOUNT_ID,
        "merchant_name": "Synthetic merchant",
        "amount": amount,
        "date": "2026-12-01",
        "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
        "pending": pending,
        **extra,
    }


def page(added=(), modified=(), removed=(), cursor="cursor-end", has_more=False):
    return {
        "added": list(added),
        "modified": list(modified),
        "removed": [{"transaction_id": value} for value in removed],
        "next_cursor": cursor,
        "has_more": has_more,
    }


def plaid_error(code):
    error = ApiException(status=400)
    error.body = json.dumps({"error_code": code})
    return error


class PlaidSyncContractTests(unittest.TestCase):
    def test_flow_migration_hides_legacy_sync_implementation(self):
        sql = FLOW_OVERRIDE_MIGRATION.read_text(encoding="utf-8")

        self.assertIn(
            "REVOKE ALL ON FUNCTION "
            "public.apply_plaid_sync_batch_without_flow_overrides(",
            sql,
        )
        legacy_revoke = sql.split(
            "REVOKE ALL ON FUNCTION "
            "public.apply_plaid_sync_batch_without_flow_overrides(",
            1,
        )[1].split(";", 1)[0]
        self.assertIn("PUBLIC, anon, authenticated, service_role", legacy_revoke)
        wrapper = sql.split(
            "CREATE FUNCTION public.apply_plaid_sync_batch(",
            1,
        )[1]
        self.assertIn("SECURITY DEFINER", wrapper.split("$function$", 1)[0])

    def test_flow_migration_requires_mutually_unique_pair_candidates(self):
        sql = FLOW_OVERRIDE_MIGRATION.read_text(encoding="utf-8")

        self.assertIn("CREATE FUNCTION public.transaction_has_unique_flow_pair", sql)
        self.assertIn("payment_edges AS", sql)
        self.assertIn("transfer_edges AS", sql)
        self.assertIn("left_option.left_id = selected.left_id", sql)
        self.assertIn("right_reference.right_id = selected.right_id", sql)
        self.assertIn(
            "REVOKE ALL ON FUNCTION "
            "public.transaction_has_unique_flow_pair(uuid, uuid, text)",
            sql,
        )

    def test_flow_migration_adds_custom_flow_to_replica_snapshot(self):
        sql = FLOW_OVERRIDE_MIGRATION.read_text(encoding="utf-8")

        self.assertIn(
            "'custom_flow_type', transaction.custom_flow_type",
            sql,
        )
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.get_sqlite_replica_snapshot",
            sql,
        )

    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.stack.enter_context(patch.dict("os.environ", {
            "PLAID_ENV": "sandbox",
            "DASHBOARD_PLAID_ENV": "sandbox",
            "DASHBOARD_DATA_SOURCE": "sqlite",
            "PLAID_SYNC_TOMBSTONES_ENABLED": "false",
            "PLAID_SYNC_REVISIONS_ENABLED": "false",
            "PLAID_CLIENT_ID": "synthetic-client",
            "PLAID_SECRET": "synthetic-secret",
            "PLAID_SANDBOX_CLIENT_ID": "synthetic-client",
            "PLAID_SANDBOX_SECRET": "synthetic-secret",
            "PLAID_DEVELOPMENT_CLIENT_ID": "synthetic-client",
            "PLAID_DEVELOPMENT_SECRET": "synthetic-secret",
            "PLAID_PRODUCTION_CLIENT_ID": "synthetic-client",
            "PLAID_PRODUCTION_SECRET": "synthetic-secret",
            "SUPABASE_URL": "http://127.0.0.1:9",
            "SUPABASE_ANON_KEY": "synthetic-anon-key",
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic-service-key",
            "SUPABASE_USER_ID": "00000000-0000-0000-0000-000000000001",
            "PLAID_TOKEN_ENCRYPTION_KEY": "synthetic-key",
        }))
        cls.stack.enter_context(patch(
            "socket.socket.connect",
            side_effect=AssertionError("Network access is forbidden in sync tests."),
        ))
        cls.stack.enter_context(patch(
            "socket.socket.connect_ex",
            side_effect=AssertionError("Network access is forbidden in sync tests."),
        ))
        global database
        database = importlib.import_module("app.database")
        cls.plaid_client = importlib.import_module("app.plaid_client")
        cls.plaid_sync = importlib.import_module("app.plaid_sync")
        cls.auth = importlib.import_module("app.auth")
        cls.supabase_client = importlib.import_module("app.supabase_client")
        import_directory = cls.stack.enter_context(tempfile.TemporaryDirectory())
        with patch.object(database, "DB_NAME", str(Path(import_directory) / "import.db")):
            cls.main = importlib.import_module("app.main")

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temporary_directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(
            database, "DB_NAME", str(Path(temporary_directory) / "test.db")
        ))
        database.create_tables()
        self.user = self.auth.AuthenticatedUser(USER_ID, "synthetic-auth-token")
        self.item = {
            "id": ITEM_ID,
            "access_token": ACCESS_TOKEN,
            "environment": "sandbox",
            "sync_cursor": "cursor-start",
        }
        self.stack.enter_context(patch.object(
            self.main, "_get_user_plaid_item", return_value=self.item
        ))
        self.fetch = self.stack.enter_context(patch.object(self.main, "get_transactions"))
        self.stack.enter_context(patch.object(
            self.main,
            "_ensure_supabase_item_accounts",
            return_value=(USER_ID, ITEM_ID, {ACCOUNT_ID: "stored-account"}),
        ))
        self.pending_lookup = self.stack.enter_context(patch.object(
            self.main, "find_pending_supabase_recovery", return_value=None
        ))
        self.supabase_write = self.stack.enter_context(patch.object(
            self.main, "prepare_supabase_recovery", return_value="prepared"
        ))
        self.recovery_apply = self.stack.enter_context(patch.object(
            self.main, "apply_supabase_recovery"
        ))

    def sync(self):
        return self.main.simple_transactions(item_id=ITEM_ID, user=self.user)

    def seed(self, transaction_id, amount, item_id=ITEM_ID, environment="sandbox"):
        database.save_transaction(
            transaction_id, "Before", amount, "2026-12-01", "FOOD_AND_DRINK",
            item_id=item_id, environment=environment,
        )

    def rows(self):
        results = []
        for environment in ("sandbox", "production"):
            for transaction_id, item_id, _, amount, _, _, override in (
                database.get_recent_transactions(environment)
            ):
                results.append((transaction_id, item_id, environment, amount, override))
        return sorted(results, key=lambda row: (row[2], row[1], row[0]))

    def test_existing_replay_uses_supabase_receipt_idempotency(self):
        self.fetch.return_value = page(added=[transaction("purchase", amount=12)])

        self.sync()
        self.sync()

        self.assertEqual(self.rows(), [])
        self.assertEqual(self.supabase_write.call_count, 2)
        self.assertEqual(self.recovery_apply.call_count, 2)

    def test_first_request_failure_does_not_write_or_mark_success(self):
        self.fetch.side_effect = plaid_error("INTERNAL_SERVER_ERROR")

        with self.assertRaises(self.main.HTTPException):
            self.sync()

        self.assertEqual(self.rows(), [])
        self.supabase_write.assert_not_called()

    def test_client_sends_persisted_cursor(self):
        self.assertIn("cursor", inspect.signature(self.plaid_client.get_transactions).parameters)
        client = Mock()
        client.transactions_sync.return_value = SimpleNamespace(to_dict=lambda: page())
        with patch.object(self.plaid_client, "get_plaid_client", return_value=client):
            self.plaid_client.get_transactions(ACCESS_TOKEN, "sandbox", cursor="cursor-start")
        self.assertEqual(client.transactions_sync.call_args.args[0].cursor, "cursor-start")

    def test_client_omits_cursor_for_existing_callers(self):
        client = Mock()
        client.transactions_sync.return_value = SimpleNamespace(to_dict=lambda: page())
        with patch.object(self.plaid_client, "get_plaid_client", return_value=client):
            self.plaid_client.get_transactions(ACCESS_TOKEN, "sandbox")
        self.assertNotIn("cursor", client.transactions_sync.call_args.args[0].to_dict())

    def test_batch_rpc_passes_scope_cursor_and_updates_without_rewriting(self):
        batch = {
            "added": [transaction(
                "new", date=date(2026, 12, 1), custom_category="MEDICAL",
                authorized_date=date(2026, 11, 30),
            )],
            "modified": [transaction("changed")],
            "removed": [{"transaction_id": "removed", "account_id": ACCOUNT_ID}],
            "next_cursor": "cursor-end",
        }
        original_batch = deepcopy(batch)
        client = Mock()
        client.rpc.return_value.execute.return_value = SimpleNamespace(data="applied")
        with patch.object(self.supabase_client, "get_supabase_client", return_value=client):
            self.supabase_client.apply_supabase_transaction_batch(
                "batch-id", USER_ID, ITEM_ID, "sandbox", "cursor-start", batch
            )

        client.rpc.assert_called_once_with("apply_plaid_sync_batch", {
            "p_batch_id": "batch-id",
            "p_user_id": USER_ID,
            "p_item_id": ITEM_ID,
            "p_environment": "sandbox",
            "p_expected_cursor": "cursor-start",
            "p_next_cursor": "cursor-end",
            "p_added": [transaction("new")],
            "p_modified": batch["modified"],
            "p_removed": [{"transaction_id": "removed"}],
        })
        json.dumps(client.rpc.call_args.args[1])
        self.assertEqual(batch, original_batch)

    def test_batch_rpc_rejects_unexpected_result(self):
        client = Mock()
        client.rpc.return_value.execute.return_value = SimpleNamespace(data=None)
        batch = {"added": [], "modified": [], "removed": [], "next_cursor": "next"}
        with patch.object(self.supabase_client, "get_supabase_client", return_value=client):
            with self.assertRaises(self.supabase_client.SupabaseWriteError):
                self.supabase_client.apply_supabase_transaction_batch(
                    "batch-id", USER_ID, ITEM_ID, "sandbox", None, batch
                )

    def test_normalization_preserves_safe_metadata_and_drops_account_numbers(self):
        metadata_transaction = transaction(
            "metadata",
            name="Zelle transfer",
            original_description="ZELLE TO JANE DOE",
            payment_channel="online",
            merchant_entity_id="merchant-entity",
            payment_meta={
                "payee": "Jane Doe",
                "payer": "Victor",
                "payment_method": "Zelle",
                "reference_number": "private-reference",
            },
            counterparties=[
                {
                    "name": "Jane Doe",
                    "entity_id": "counterparty-entity",
                    "confidence_level": "HIGH",
                    "account_numbers": {"account_number": "secret"},
                },
                {
                    "name": "Processor",
                    "entity_id": "processor-entity",
                    "confidence_level": "MEDIUM",
                    "account_numbers": {"routing_number": "secret"},
                },
                None,
            ],
            personal_finance_category={
                "primary": "TRANSFER_OUT",
                "detailed": "TRANSFER_OUT_ACCOUNT_TRANSFER",
                "confidence_level": "VERY_HIGH",
            },
        )

        normalized = self.supabase_client.normalize_transaction_batch({
            "added": [metadata_transaction],
            "modified": [],
            "removed": [],
            "next_cursor": "cursor-next",
        })["added"][0]

        self.assertEqual(normalized["plaid_metadata"], {
            "name": "Zelle transfer",
            "original_description": "ZELLE TO JANE DOE",
            "payment_channel": "online",
            "merchant_entity_id": "merchant-entity",
            "payment_meta": {
                "payee": "Jane Doe",
                "payer": "Victor",
                "payment_method": "Zelle",
            },
            "counterparties": [{
                "name": "Jane Doe",
                "entity_id": "counterparty-entity",
                "confidence_level": "HIGH",
            }, {
                "name": "Processor",
                "entity_id": "processor-entity",
                "confidence_level": "MEDIUM",
            }],
            "personal_finance_category": {
                "detailed": "TRANSFER_OUT_ACCOUNT_TRANSFER",
                "confidence_level": "VERY_HIGH",
            },
        })
        serialized = json.dumps(normalized)
        self.assertNotIn("account_number", serialized)
        self.assertNotIn("routing_number", serialized)
        self.assertNotIn("private-reference", serialized)

    def test_normalization_allows_zelle_without_recipient_metadata(self):
        normalized = self.supabase_client.normalize_transaction_batch({
            "added": [transaction(
                "zelle-no-recipient",
                name="Zelle",
                original_description="ZELLE TRANSFER",
                payment_meta={
                    "payee": None,
                    "payer": None,
                    "payment_method": "Zelle",
                },
                counterparties=[],
            )],
            "modified": [],
            "removed": [],
            "next_cursor": "cursor-next",
        })["added"][0]

        self.assertEqual(
            normalized["plaid_metadata"]["payment_meta"],
            {
                "payee": None,
                "payer": None,
                "payment_method": "Zelle",
            },
        )
        self.assertEqual(
            normalized["plaid_metadata"]["counterparties"],
            [],
        )

    def test_normalization_handles_missing_null_and_blank_metadata(self):
        rows = [
            transaction("minimal"),
            transaction(
                "nullable",
                name=None,
                original_description="   ",
                merchant_entity_id=None,
                payment_meta=None,
                counterparties=None,
                payment_channel=None,
                personal_finance_category=None,
            ),
        ]

        normalized = self.supabase_client.normalize_transaction_batch({
            "added": rows,
            "modified": [],
            "removed": [],
            "next_cursor": "cursor-next",
        })["added"]

        self.assertTrue(all("plaid_metadata" not in row for row in normalized))
        self.assertTrue(all(
            "personal_finance_category" not in row
            for row in normalized[1:]
        ))

    def test_normalization_preserves_merchant_fallback_for_blank_merchant(self):
        normalized = self.supabase_client.normalize_transaction_batch({
            "added": [transaction(
                "description-only",
                merchant_name=None,
                original_description="ZELLE TO RECIPIENT",
                payment_meta={"payee": "Recipient"},
            )],
            "modified": [],
            "removed": [],
            "next_cursor": "cursor-next",
        })["added"][0]

        self.assertIsNone(normalized["merchant_name"])
        self.assertEqual(
            normalized["plaid_metadata"]["original_description"],
            "ZELLE TO RECIPIENT",
        )
        self.assertEqual(
            normalized["plaid_metadata"]["payment_meta"]["payee"],
            "Recipient",
        )

    def test_recovery_preparation_preserves_normalized_metadata(self):
        from app.auth import AuthenticatedUser
        from app.supabase_sync_recovery import prepare_supabase_recovery

        owner = AuthenticatedUser(
            "00000000-0000-0000-0000-000000000001",
            "synthetic-auth-token",
        )
        item_id = "00000000-0000-0000-0000-000000000003"
        batch_id = "00000000-0000-0000-0000-000000000004"
        client = Mock()
        client.rpc.return_value.execute.return_value = SimpleNamespace(
            data="prepared"
        )
        batch = {
            "added": [transaction(
                "recipient",
                name="Zelle",
                original_description="ZELLE TO RECIPIENT",
                payment_meta={"payee": "Recipient"},
            )],
            "modified": [],
            "removed": [],
            "next_cursor": "cursor-next",
        }

        with patch(
            "app.supabase_sync_recovery.get_supabase_client",
            return_value=client,
        ):
            result = prepare_supabase_recovery(
                owner,
                item_id,
                "sandbox",
                batch_id,
                "cursor-start",
                batch,
            )

        self.assertEqual(result, "prepared")
        params = client.rpc.call_args.args[1]
        self.assertEqual(
            params["p_added"][0]["plaid_metadata"]["payment_meta"]["payee"],
            "Recipient",
        )
        self.assertEqual(
            params["p_added"][0]["plaid_metadata"]["original_description"],
            "ZELLE TO RECIPIENT",
        )

    def test_collector_returns_all_changes_and_final_cursor_without_writes(self):
        self.fetch.side_effect = [
            page(
                added=[transaction("one")],
                modified=[transaction("changed", amount=15)],
                cursor="cursor-page",
                has_more=True,
            ),
            page(added=[transaction("two")], removed=["old"], cursor="cursor-final"),
        ]

        result = self.plaid_sync.collect_transaction_updates(
            self.fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
        )

        self.assertEqual(self.fetch.call_args_list, [
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-start"),
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-page"),
        ])
        self.assertEqual(result, {
            "added": [transaction("one"), transaction("two")],
            "modified": [transaction("changed", amount=15)],
            "removed": [{"transaction_id": "old"}],
            "next_cursor": "cursor-final",
        })
        self.assertEqual(self.rows(), [])
        self.supabase_write.assert_not_called()

    def test_collector_restarts_and_discards_mutated_attempt(self):
        self.fetch.side_effect = [
            page(added=[transaction("discarded")], cursor="cursor-page", has_more=True),
            plaid_error("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"),
            page(removed=["old"], cursor="cursor-retry", has_more=True),
            page(added=[transaction("kept")], cursor="cursor-final"),
        ]

        result = self.plaid_sync.collect_transaction_updates(
            self.fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
        )

        self.assertEqual(self.fetch.call_args_list, [
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-start"),
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-page"),
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-start"),
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-retry"),
        ])
        self.assertEqual(result["added"], [transaction("kept")])
        self.assertEqual(result["removed"], [{"transaction_id": "old"}])
        self.assertEqual(result["next_cursor"], "cursor-final")
        self.assertEqual(self.rows(), [])
        self.supabase_write.assert_not_called()

    def test_collector_bounds_mutation_retries_without_writes(self):
        self.fetch.side_effect = [
            page(added=[transaction("partial")], cursor="cursor-page", has_more=True),
            plaid_error("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"),
            page(cursor="cursor-page", has_more=True),
            plaid_error("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"),
            page(cursor="cursor-page", has_more=True),
            plaid_error("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"),
        ]

        with self.assertRaises(ApiException):
            self.plaid_sync.collect_transaction_updates(
                self.fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
            )

        self.assertEqual(self.fetch.call_count, 6)
        self.assertEqual(
            [entry.kwargs["cursor"] for entry in self.fetch.call_args_list],
            ["cursor-start", "cursor-page"] * 3,
        )
        self.assertEqual(self.rows(), [])
        self.supabase_write.assert_not_called()

    def test_collector_accepts_mutation_error_body_as_bytes(self):
        error = plaid_error("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION")
        error.body = error.body.encode("utf-8")
        self.fetch.side_effect = [
            page(cursor="cursor-page", has_more=True),
            error,
            page(cursor="cursor-final"),
        ]

        result = self.plaid_sync.collect_transaction_updates(
            self.fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
        )

        self.assertEqual(result["next_cursor"], "cursor-final")
        self.assertEqual(
            [entry.kwargs["cursor"] for entry in self.fetch.call_args_list],
            ["cursor-start", "cursor-page", "cursor-start"],
        )

    def test_collector_propagates_page_errors_without_writes(self):
        failure = plaid_error("INTERNAL_SERVER_ERROR")
        self.fetch.side_effect = [
            page(added=[transaction("partial")], cursor="cursor-page", has_more=True),
            failure,
        ]

        with self.assertRaises(ApiException) as raised:
            self.plaid_sync.collect_transaction_updates(
                self.fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
            )

        self.assertIs(raised.exception, failure)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.rows(), [])
        self.supabase_write.assert_not_called()

    def test_collector_does_not_retry_unparseable_plaid_errors(self):
        failure = plaid_error("INTERNAL_SERVER_ERROR")
        failure.body = b"not-json"
        self.fetch.side_effect = failure

        with self.assertRaises(ApiException) as raised:
            self.plaid_sync.collect_transaction_updates(
                self.fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
            )

        self.assertIs(raised.exception, failure)
        self.fetch.assert_called_once()

    def test_collector_rejects_malformed_and_repeated_cursors(self):
        bad_pages = [
            [page(cursor="", has_more=True)],
            [page(cursor="cursor-start", has_more=True)],
            [page(added=[transaction("partial")], cursor="", has_more=False)],
            [page(cursor="cursor-page", has_more=True), {"has_more": False}],
            [page(removed=[""], cursor="cursor-final")],
            [page(added=[{"transaction_id": "missing-account"}])],
        ]
        for responses in bad_pages:
            with self.subTest(responses=responses):
                fetch = Mock(side_effect=responses)
                with self.assertRaises(self.plaid_sync.InvalidSyncPageError):
                    self.plaid_sync.collect_transaction_updates(
                        fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
                    )

        self.assertEqual(self.rows(), [])
        self.supabase_write.assert_not_called()

    def test_collector_allows_initial_not_ready_empty_cursor(self):
        self.fetch.return_value = page(cursor="")

        result = self.plaid_sync.collect_transaction_updates(
            self.fetch, ACCESS_TOKEN, "sandbox"
        )

        self.assertEqual(result, {
            "added": [], "modified": [], "removed": [], "next_cursor": ""
        })

    def test_pending_override_plan_is_scoped_and_does_not_change_records(self):
        pending = {
            "transaction_id": "pending",
            "account_id": ACCOUNT_ID,
            "user_id": USER_ID,
            "item_id": ITEM_ID,
            "environment": "sandbox",
            "pending": True,
            "custom_category": "TRAVEL",
        }
        updates = {
            "added": [transaction("posted", pending_transaction_id="pending")],
            "modified": [],
            "removed": [{"transaction_id": "pending"}],
        }
        original_updates = deepcopy(updates)
        original_pending = deepcopy(pending)

        transfers = self.plaid_sync.plan_pending_category_transfers(
            updates, [pending], user_id=USER_ID, item_id=ITEM_ID, environment="sandbox"
        )

        self.assertEqual(transfers, [{
            "transaction_id": "posted",
            "pending_transaction_id": "pending",
            "account_id": ACCOUNT_ID,
            "custom_category": "TRAVEL",
        }])
        self.assertEqual(updates, original_updates)
        self.assertEqual(pending, original_pending)
        self.assertEqual(self.rows(), [])

    def test_pending_override_plan_never_overwrites_or_guesses_identity(self):
        pending = {
            "transaction_id": "pending",
            "account_id": ACCOUNT_ID,
            "user_id": USER_ID,
            "item_id": ITEM_ID,
            "environment": "sandbox",
            "pending": True,
            "custom_category": "TRAVEL",
        }
        posted = transaction("posted", pending_transaction_id="pending")
        updates = {
            "added": [posted], "modified": [],
            "removed": [{"transaction_id": "pending"}],
        }
        conflicting_destination = {
            **pending, "transaction_id": "posted",
            "pending": False, "custom_category": "MEDICAL",
        }
        cases = [
            ([pending, conflicting_destination], updates),
            ([pending, {**conflicting_destination, "custom_category": None}], updates),
            ([pending, {**conflicting_destination, "account_id": "other",
                        "custom_category": None}], updates),
            ([{**pending, "account_id": "other"}], updates),
            ([{**pending, "user_id": "other"}], updates),
            ([{**pending, "item_id": "other"}], updates),
            ([{**pending, "environment": "production"}], updates),
            ([{**pending, "pending": False}], updates),
            ([pending], {**updates, "removed": []}),
            ([pending], {**updates, "added": [transaction("posted")]}),
        ]
        for records, batch in cases:
            with self.subTest(records=records, batch=batch):
                self.assertEqual(
                    self.plaid_sync.plan_pending_category_transfers(
                        batch, records, user_id=USER_ID, item_id=ITEM_ID,
                        environment="sandbox",
                    ),
                    [],
                )

    def test_pending_override_is_planned_across_collected_pages(self):
        self.fetch.side_effect = [
            page(removed=["pending"], cursor="cursor-page", has_more=True),
            page(added=[transaction("posted", pending_transaction_id="pending")]),
        ]
        pending = {
            "transaction_id": "pending", "account_id": ACCOUNT_ID,
            "user_id": USER_ID, "item_id": ITEM_ID, "environment": "sandbox",
            "pending": True, "custom_category": "TRAVEL",
        }

        updates = self.plaid_sync.collect_transaction_updates(
            self.fetch, ACCESS_TOKEN, "sandbox", "cursor-start"
        )
        transfers = self.plaid_sync.plan_pending_category_transfers(
            updates, [pending], user_id=USER_ID, item_id=ITEM_ID, environment="sandbox"
        )

        self.assertEqual(transfers, [{
            "transaction_id": "posted", "pending_transaction_id": "pending",
            "account_id": ACCOUNT_ID, "custom_category": "TRAVEL",
        }])
        self.assertEqual(self.rows(), [])
        self.supabase_write.assert_not_called()

    def test_pending_override_plan_rejects_ambiguous_posted_matches(self):
        updates = {
            "added": [
                transaction("posted-one", pending_transaction_id="pending"),
                transaction("posted-two", pending_transaction_id="pending"),
            ],
            "modified": [],
            "removed": [{"transaction_id": "pending"}],
        }

        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.plaid_sync.plan_pending_category_transfers(
                updates, [], user_id=USER_ID, item_id=ITEM_ID, environment="sandbox"
            )

    def test_fetches_all_pages_before_applying_the_batch(self):
        self.fetch.side_effect = [
            page(added=[transaction("one")], cursor="cursor-page", has_more=True),
            page(added=[transaction("two")]),
        ]

        self.sync()

        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(
            self.fetch.call_args_list,
            [
                call(ACCESS_TOKEN, "sandbox", cursor="cursor-start"),
                call(ACCESS_TOKEN, "sandbox", cursor="cursor-page"),
            ],
        )
        batch = self.supabase_write.call_args.args[5]
        self.assertEqual(batch["added"], [transaction("one"), transaction("two")])
        self.assertEqual(batch["next_cursor"], "cursor-end")
        self.recovery_apply.assert_called_once()

    def test_modified_and_removed_are_scoped_and_preserve_overrides(self):
        self.fetch.return_value = page(
            added=[transaction("add")],
            modified=[transaction("modify", amount=15)],
            removed=["remove"],
        )

        self.sync()

        batch = self.supabase_write.call_args.args[5]
        self.assertEqual(batch["added"], [transaction("add")])
        self.assertEqual(batch["modified"], [transaction("modify", amount=15)])
        self.assertEqual(batch["removed"], [{"transaction_id": "remove"}])
        self.assertNotIn("custom_category", batch["modified"][0])

    def test_pending_override_moves_to_matching_posted_transaction_across_pages(self):
        self.fetch.side_effect = [
            page(removed=["pending"], cursor="cursor-page", has_more=True),
            page(added=[transaction(
                "posted", amount=12, pending_transaction_id="pending"
            )]),
        ]

        self.sync()

        batch = self.supabase_write.call_args.args[5]
        self.assertEqual(batch["added"][0]["pending_transaction_id"], "pending")
        self.assertEqual(batch["removed"], [{"transaction_id": "pending"}])
        self.assertNotIn("custom_category", batch["added"][0])

    def test_pagination_mutation_restarts_from_original_cursor_and_discards_pages(self):
        self.fetch.side_effect = [
            page(added=[transaction("discarded")], cursor="cursor-page", has_more=True),
            plaid_error("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"),
            page(added=[transaction("kept")], cursor="cursor-retry", has_more=True),
            page(added=[transaction("last")]),
        ]

        self.sync()

        self.assertEqual(self.fetch.call_args_list, [
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-start"),
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-page"),
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-start"),
            call(ACCESS_TOKEN, "sandbox", cursor="cursor-retry"),
        ])
        batch = self.supabase_write.call_args.args[5]
        self.assertEqual([row["transaction_id"] for row in batch["added"]], ["kept", "last"])
        self.assertEqual(self.supabase_write.call_count, 1)

    def test_later_page_failure_leaves_batch_and_cursor_uncommitted(self):
        self.fetch.side_effect = [
            page(added=[transaction("partial")], cursor="cursor-page", has_more=True),
            plaid_error("INTERNAL_SERVER_ERROR"),
        ]

        with self.assertRaises(self.main.HTTPException):
            self.sync()

        self.assertEqual(self.rows(), [])
        self.assertEqual(self.item["sync_cursor"], "cursor-start")
        self.supabase_write.assert_not_called()

    def test_supabase_failure_does_not_advance_the_cursor(self):
        self.fetch.return_value = page(added=[transaction("partial")])
        self.recovery_apply.side_effect = self.supabase_client.SupabaseWriteError(
            "Synthetic failure"
        )

        with self.assertRaises(self.main.HTTPException):
            self.sync()

        self.assertEqual(self.rows(), [])
        self.assertEqual(self.item["sync_cursor"], "cursor-start")

    def test_pending_recovery_is_applied_before_fetching_and_cursor_is_reloaded(self):
        events = []
        recovered_item = {**self.item, "sync_cursor": "cursor-recovered"}
        self.main._get_user_plaid_item.side_effect = [self.item, recovered_item]
        self.pending_lookup.return_value = str(uuid4())
        self.recovery_apply.side_effect = lambda *_args: events.append("apply")
        self.fetch.side_effect = lambda *_args, **_kwargs: (
            events.append("fetch") or page(cursor="cursor-next")
        )

        self.sync()

        self.recovery_apply.assert_any_call(
            self.user, ITEM_ID, "sandbox", self.pending_lookup.return_value
        )
        self.fetch.assert_called_once_with(
            ACCESS_TOKEN, "sandbox", cursor="cursor-recovered"
        )
        self.assertEqual(events, ["apply", "fetch", "apply"])


if __name__ == "__main__":
    unittest.main()
