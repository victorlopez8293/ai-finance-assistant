import importlib
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4


USER_ID = "00000000-0000-0000-0000-000000000001"
ITEM_ID = "00000000-0000-0000-0000-000000000002"


def transaction(transaction_id, *, pending=False, **extra):
    return {
        "transaction_id": transaction_id,
        "account_id": "synthetic-account",
        "merchant_name": "Synthetic merchant",
        "amount": 12.5,
        "date": "2026-12-01",
        "pending": pending,
        "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
        **extra,
    }


def batch(*, added=(), modified=(), removed=(), cursor="cursor-end"):
    return {
        "added": list(added),
        "modified": list(modified),
        "removed": [{"transaction_id": value} for value in removed],
        "next_cursor": cursor,
    }


class SQLiteReplicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.stack.enter_context(patch.dict(os.environ, {
            "PLAID_ENV": "sandbox", "DASHBOARD_PLAID_ENV": "sandbox",
            "DASHBOARD_DATA_SOURCE": "sqlite", "PLAID_SYNC_TOMBSTONES_ENABLED": "true",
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
        cls.db = importlib.import_module("app.database")
        cls.replication = importlib.import_module("app.sqlite_replication")
        cls.auth = importlib.import_module("app.auth")

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(self.db, "DB_NAME", str(Path(temp) / "replica.db")))
        self.stack.enter_context(patch.object(self.db, "PLAID_SYNC_TOMBSTONES_ENABLED", True))
        self.stack.enter_context(patch.object(self.db, "SUPABASE_USER_ID", USER_ID))
        self.stack.enter_context(patch.object(self.replication, "get_supabase_user_id", return_value=USER_ID))
        self.remote = self.stack.enter_context(patch.object(
            self.replication, "apply_supabase_transaction_batch"
        ))
        self.snapshot = self.stack.enter_context(patch.object(
            self.replication, "get_sqlite_replica_snapshot", side_effect=self.local_snapshot
        ))
        self.db.create_tables()
        self.replication.initialize_sqlite_replication()
        self.user = self.auth.AuthenticatedUser(USER_ID, "synthetic-token")
        for environment in ("sandbox", "production"):
            self.replication.reconcile_sqlite(self.user, environment)

    def local_snapshot(self, user_id, environment):
        with closing(self.db.get_connection()) as conn:
            results = conn.execute("""
                SELECT t.item_id, t.id, t.merchant, t.amount, t.transaction_date,
                       t.category, t.custom_category, t.custom_flow_type,
                       t.excluded_from_dashboard,
                       s.plaid_account_id, s.pending, s.plaid_removed
                FROM transactions t LEFT JOIN sync_transaction_state s
                  ON s.environment = t.environment AND s.item_id = t.item_id
                 AND s.transaction_id = t.id
                WHERE t.environment = ?
            """, (environment,)).fetchall()
        return {
            "user_id": user_id, "environment": environment,
            "transactions": [{
                "item_id": item, "transaction_id": ident,
                "account_id": account or "synthetic-account",
                "account_environment": environment,
                "merchant": merchant, "amount": amount, "date": date,
                "category": category, "custom_category": override,
                "custom_flow_type": flow_override,
                "excluded_from_dashboard": bool(excluded), "pending": bool(pending),
                "plaid_removed": bool(removed),
            } for item, ident, merchant, amount, date, category, override,
                   flow_override, excluded, account, pending, removed in results],
        }

    def test_account_metadata_and_transaction_currency_reconcile_atomically(self):
        row = {
            "item_id": ITEM_ID,
            "transaction_id": "metadata-transaction",
            "account_relationship_id": "account-row-1",
            "account_id": "synthetic-account",
            "account_environment": "sandbox",
            "merchant": "Synthetic",
            "amount": 12.5,
            "transaction_currency_code": "USD",
            "date": "2026-12-01",
            "category": "FOOD_AND_DRINK",
            "custom_category": None,
            "custom_flow_type": None,
            "excluded_from_dashboard": False,
            "pending": False,
            "plaid_removed": False,
        }
        snapshot = {
            "user_id": USER_ID,
            "environment": "sandbox",
            "accounts": [{
                "account_relationship_id": "account-row-1",
                "item_id": ITEM_ID,
                "account_id": "synthetic-account",
                "account_environment": "sandbox",
                "account_type": "credit",
                "account_subtype": "credit card",
                "currency_code": "USD",
            }],
            "transactions": [row],
        }
        self.snapshot.side_effect = None
        self.snapshot.return_value = snapshot

        self.replication.reconcile_sqlite(self.user, "sandbox")

        context = self.db.get_monthly_transaction_context("2026-12")
        self.assertEqual(context[0][6:], (
            None, "USD", 0, "synthetic-account", "account-row-1",
            "credit", "credit card", "USD",
        ))
        self.db.update_transaction_category(
            "metadata-transaction", ITEM_ID, "TRAVEL"
        )
        self.snapshot.return_value["transactions"][0]["custom_category"] = "TRAVEL"
        self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(
            self.db.get_dashboard_transactions(),
            [(12.5, "FOOD_AND_DRINK", "TRAVEL")],
        )

        before = self.db.get_monthly_transaction_context("2026-12")
        self.snapshot.return_value["accounts"][0]["account_environment"] = "production"
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(self.user, "sandbox")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_monthly_transaction_context("2026-12")
        with closing(self.db.get_connection()) as connection:
            account_type = connection.execute(
                "SELECT account_type FROM replica_accounts"
            ).fetchone()[0]
        self.assertEqual(account_type, "credit")
        self.assertEqual(before[0][11], "credit")

    def sync(self, value, batch_id=None, item=ITEM_ID, environment="sandbox"):
        batch_id = batch_id or str(uuid4())
        self.replication.commit_and_replicate(
            self.user, item, environment, batch_id, None, value
        )
        self.replication.reconcile_sqlite(self.user, environment)
        return batch_id

    def state(self, batch_id):
        with closing(self.db.get_connection()) as conn:
            return conn.execute(
                "SELECT state FROM sync_replication_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()[0]

    def test_remote_failure_blocks_reads_and_safe_retry_recovers(self):
        self.db.save_transaction("old", "Old", 3, "2026-11-01", "TRAVEL", item_id=ITEM_ID)
        self.remote.side_effect = RuntimeError("synthetic remote failure")
        batch_id = str(uuid4())
        changes = batch(added=[transaction("new")], removed=["old"])
        with self.assertRaises(RuntimeError):
            self.sync(changes, batch_id)
        self.assertEqual(self.state(batch_id), "prepared")
        for read in (
            self.db.get_dashboard_transactions, self.db.get_recent_transactions,
            self.db.get_available_months,
            lambda: self.db.get_transactions_by_category("TRAVEL"),
            lambda: self.db.update_transaction_category("old", ITEM_ID, "MEDICAL"),
        ):
            with self.assertRaises(self.db.ReplicaStaleError):
                read()
        self.remote.side_effect = None
        self.sync(changes, batch_id)
        self.assertEqual(self.state(batch_id), "applied")
        self.assertEqual(self.db.get_dashboard_transactions(), [(12.5, "FOOD_AND_DRINK", None)])
        self.assertEqual(self.remote.call_count, 2)

    def test_replication_failure_retries_confirmed_batch_without_remote_replay(self):
        batch_id = str(uuid4())
        changes = batch(added=[transaction("new")])
        with patch.object(
            self.replication, "_apply_committed", side_effect=sqlite3.OperationalError("synthetic")
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.sync(changes, batch_id)
        self.assertEqual(self.state(batch_id), "committed")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_recent_transactions()
        self.sync(changes, batch_id)
        self.sync(changes, batch_id)
        self.assertEqual(self.remote.call_count, 1)
        self.assertEqual(len(self.db.get_recent_transactions()), 1)
        with self.assertRaises(self.replication.ReplicationError):
            self.sync(batch(added=[transaction("different")]), batch_id)

    def test_lost_commit_response_retries_same_batch_and_recovers(self):
        batch_id = str(uuid4())
        committed = set()

        def remote(batch_id, *_args):
            if batch_id not in committed:
                committed.add(batch_id)
                raise TimeoutError("synthetic response lost after commit")

        self.remote.side_effect = remote
        changes = batch(added=[transaction("new")])
        with self.assertRaises(TimeoutError):
            self.sync(changes, batch_id)
        self.assertEqual(self.state(batch_id), "prepared")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.replication.recover_sqlite_batch(self.user, batch_id)
        self.assertEqual(self.state(batch_id), "applied")
        self.assertEqual(len(committed), 1)
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_recent_transactions()
        self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(len(self.db.get_recent_transactions()), 1)

    def test_batch_recovery_requires_owner_and_known_batch(self):
        other = self.auth.AuthenticatedUser("other-user", "synthetic-token")
        for user, batch_id in ((other, str(uuid4())), (self.user, str(uuid4()))):
            with self.assertRaises(self.replication.ReplicationError):
                self.replication.recover_sqlite_batch(user, batch_id)
        self.remote.assert_not_called()

    def test_reconciliation_initially_requires_complete_matching_snapshot(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            self.db, "DB_NAME", str(Path(temp) / "new.db")
        ):
            self.db.create_tables()
            self.replication.initialize_sqlite_replication()
            with self.assertRaises(self.db.ReplicaStaleError):
                self.db.get_dashboard_transactions()
            self.snapshot.side_effect = None
            remote = {
                "item_id": ITEM_ID, "transaction_id": "remote",
                "account_id": "synthetic-account", "account_environment": "sandbox",
                "merchant": "Shop", "amount": 9, "date": "2026-12-01",
                "category": "FOOD_AND_DRINK", "custom_category": "TRAVEL",
                "custom_flow_type": None,
                "excluded_from_dashboard": False, "pending": False, "plaid_removed": False,
            }
            self.snapshot.return_value = {
                "user_id": USER_ID, "environment": "sandbox", "transactions": [remote]
            }
            self.replication.reconcile_sqlite(self.user, "sandbox")
            self.assertEqual(self.db.get_dashboard_transactions(), [(9, "FOOD_AND_DRINK", "TRAVEL")])
            self.assertTrue(self.db.reset_transaction_category("remote", ITEM_ID))
            with self.assertRaises(self.replication.ReplicationError):
                self.replication.reconcile_sqlite(self.user, "sandbox")
            with self.assertRaises(self.db.ReplicaStaleError):
                self.db.get_dashboard_transactions()
            with closing(self.db.get_connection()) as conn:
                self.assertIsNone(conn.execute(
                    "SELECT custom_category FROM transactions WHERE id = 'remote'"
                ).fetchone()[0])

    def test_reconciliation_failure_and_scope_fail_closed(self):
        self.db.save_transaction("local", "Local", 3, "2026-11-01", "TRAVEL", item_id=ITEM_ID)
        self.snapshot.side_effect = None
        self.snapshot.return_value = {
            "user_id": USER_ID, "environment": "sandbox", "transactions": []
        }
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(self.user, "sandbox")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_recent_transactions()
        other = self.auth.AuthenticatedUser("other-user", "synthetic-token")
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(other, "sandbox")
        self.snapshot.return_value = {
            "user_id": "other-user", "environment": "sandbox", "transactions": []
        }
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(self.user, "sandbox")

    def test_committed_batch_remains_stale_until_reconciled(self):
        self.replication.commit_and_replicate(
            self.user, ITEM_ID, "sandbox", str(uuid4()), None,
            batch(added=[transaction("new")]),
        )
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(len(self.db.get_dashboard_transactions()), 1)

    def test_ongoing_snapshot_updates_rows_and_applies_tombstones(self):
        self.db.save_transaction("local", "Before", 3, "2026-11-01", "TRAVEL", item_id=ITEM_ID)
        snapshot = self.local_snapshot(USER_ID, "sandbox")
        snapshot["transactions"][0].update({
            "merchant": "After", "amount": 7, "plaid_removed": True,
        })
        self.snapshot.side_effect = None
        self.snapshot.return_value = snapshot
        self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(self.db.get_dashboard_transactions(), [])
        self.assertFalse(self.db.update_transaction_category("local", ITEM_ID, "MEDICAL"))
        with closing(self.db.get_connection()) as conn:
            self.assertEqual(conn.execute(
                "SELECT merchant, amount FROM transactions WHERE id = 'local'"
            ).fetchone(), ("After", 7))

    def test_old_history_remains_after_later_batches(self):
        self.sync(batch(added=[transaction("old", date="2020-01-01")], cursor="one"))
        self.sync(batch(added=[transaction("new")], cursor="two"))
        self.assertEqual(
            {row[0] for row in self.db.get_recent_transactions()}, {"old", "new"}
        )
        self.assertEqual(self.db.get_available_months(), ["2026-12", "2020-01"])

    def test_newer_reconciliation_supersedes_older_snapshot(self):
        snapshot = self.local_snapshot(USER_ID, "sandbox")
        calls = 0

        def overlapping(_user_id, _environment):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.replication.reconcile_sqlite(self.user, "sandbox")
            return snapshot

        self.snapshot.side_effect = overlapping
        with self.assertRaisesRegex(self.replication.ReplicationError, "superseded"):
            self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(self.db.get_dashboard_transactions(), [])

    def test_reconciliation_rejects_duplicate_wrong_environment_and_network_failure(self):
        self.db.save_transaction("local", "Local", 3, "2026-11-01", "TRAVEL", item_id=ITEM_ID)
        snapshot = self.local_snapshot(USER_ID, "sandbox")
        for invalid in (
            {**snapshot, "transactions": snapshot["transactions"] * 2},
            {**snapshot, "transactions": [
                {**snapshot["transactions"][0], "account_environment": "production"}
            ]},
        ):
            self.snapshot.side_effect = None
            self.snapshot.return_value = invalid
            with self.assertRaises(self.replication.ReplicationError):
                self.replication.reconcile_sqlite(self.user, "sandbox")
            with self.assertRaises(self.db.ReplicaStaleError):
                self.db.get_recent_transactions()
        self.snapshot.side_effect = TimeoutError("synthetic snapshot failure")
        with self.assertRaises(TimeoutError):
            self.replication.reconcile_sqlite(self.user, "sandbox")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_recent_transactions()

    def test_replica_is_not_readable_after_owner_changes(self):
        with patch.object(self.db, "SUPABASE_USER_ID", str(uuid4())):
            with self.assertRaises(self.db.ReplicaStaleError):
                self.db.get_recent_transactions()

    def test_pending_override_moves_and_removed_rows_cannot_be_edited(self):
        self.sync(batch(added=[transaction("pending", pending=True)], cursor="one"))
        self.assertTrue(self.db.update_transaction_category("pending", ITEM_ID, "TRAVEL"))
        self.sync(batch(
            added=[transaction("posted", pending_transaction_id="pending")],
            removed=["pending"], cursor="two",
        ))
        self.assertEqual(self.db.get_dashboard_transactions(), [
            (12.5, "FOOD_AND_DRINK", "TRAVEL")
        ])
        self.assertEqual(self.db.get_transactions_by_category("TRAVEL"), [
            ("Synthetic merchant", 12.5, "2026-12-01")
        ])
        self.assertFalse(self.db.update_transaction_category("pending", ITEM_ID, "MEDICAL"))
        self.assertFalse(self.db.reset_transaction_category("pending", ITEM_ID))
        self.assertEqual([row[0] for row in self.db.get_recent_transactions()], ["posted"])
        self.assertEqual(self.db.get_available_months(), ["2026-12"])

    def test_flow_override_survives_modified_sync_and_pending_to_posted(self):
        self.sync(batch(added=[
            transaction("modified"),
            transaction("pending", pending=True),
        ], cursor="one"))
        with closing(self.db.get_connection()) as conn, conn:
            conn.execute(
                "UPDATE transactions SET custom_flow_type = 'expense' "
                "WHERE id IN ('modified', 'pending')"
            )

        self.sync(batch(
            added=[transaction("posted", pending_transaction_id="pending")],
            modified=[transaction("modified", amount=25)],
            removed=["pending"],
            cursor="two",
        ))

        with closing(self.db.get_connection()) as conn:
            rows = conn.execute(
                "SELECT id, custom_flow_type FROM transactions "
                "WHERE id IN ('modified', 'posted') ORDER BY id"
            ).fetchall()
        self.assertEqual(rows, [
            ("modified", "expense"),
            ("posted", "expense"),
        ])

    def test_existing_posted_reset_is_not_overwritten(self):
        self.sync(batch(added=[transaction("pending", pending=True), transaction("posted")]))
        self.db.update_transaction_category("pending", ITEM_ID, "TRAVEL")
        self.db.update_transaction_category("posted", ITEM_ID, "MEDICAL")
        self.db.reset_transaction_category("posted", ITEM_ID)
        self.sync(batch(
            added=[transaction("posted", pending_transaction_id="pending")],
            removed=["pending"], cursor="next",
        ))
        self.assertEqual(self.db.get_dashboard_transactions(), [(12.5, "FOOD_AND_DRINK", None)])

    def test_unknown_pending_account_requires_recovery_without_losing_override(self):
        self.db.save_transaction("pending", "Old", 3, "2026-11-01", "TRAVEL", item_id=ITEM_ID)
        self.db.update_transaction_category("pending", ITEM_ID, "MEDICAL")
        batch_id = str(uuid4())
        with self.assertRaises(self.replication.ReplicationError):
            self.sync(batch(
                added=[transaction("posted", pending_transaction_id="pending")],
                removed=["pending"],
            ), batch_id)
        self.assertEqual(self.state(batch_id), "committed")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        with closing(self.db.get_connection()) as conn:
            rows = conn.execute(
                "SELECT id, custom_category FROM transactions ORDER BY id"
            ).fetchall()
        self.assertEqual(rows, [("pending", "MEDICAL")])

    def test_scope_and_pending_batch_prevent_unauthorized_or_out_of_order_work(self):
        other = self.auth.AuthenticatedUser("other-user", "synthetic-token")
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.commit_and_replicate(
                other, ITEM_ID, "sandbox", str(uuid4()), None, batch()
            )
        self.remote.assert_not_called()
        self.remote.side_effect = RuntimeError("synthetic")
        with self.assertRaises(RuntimeError):
            self.sync(batch(), str(uuid4()))
        with self.assertRaises(self.replication.ReplicationError):
            self.sync(batch(cursor="another"), str(uuid4()))
        self.assertEqual(self.remote.call_count, 1)
        self.assertEqual(self.db.get_dashboard_transactions(environment="production"), [])

    def test_enabled_without_replication_storage_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            self.db, "DB_NAME", str(Path(temp) / "uninitialized.db")
        ):
            self.db.create_tables()
            with self.assertRaises(self.db.ReplicaStaleError):
                self.db.get_recent_transactions()

    def test_stale_dashboard_and_category_routes_return_503(self):
        from fastapi import HTTPException

        self.db.save_transaction("old", "Old", 3, "2026-11-01", "TRAVEL", item_id=ITEM_ID)
        self.remote.side_effect = RuntimeError("synthetic")
        with self.assertRaises(RuntimeError):
            self.sync(batch())
        main = importlib.import_module("app.main")
        repository = importlib.import_module("app.dashboard_repository")
        with patch.object(main, "DASHBOARD_DATA_SOURCE", "sqlite"), patch.object(
            main, "DASHBOARD_PLAID_ENV", "sandbox"
        ), patch.object(repository, "DASHBOARD_DATA_SOURCE", "sqlite"), patch.object(
            repository, "DASHBOARD_PLAID_ENV", "sandbox"
        ):
            with self.assertRaises(HTTPException) as raised:
                main.dashboard_data(month=None, user=self.user)
            self.assertEqual(raised.exception.status_code, 503)

            class Request:
                async def json(self):
                    return {"category": "MEDICAL"}

            operation = main.set_transaction_category("old", Request(), ITEM_ID, self.user)
            with self.assertRaises(HTTPException) as raised:
                operation.send(None)
            self.assertEqual(raised.exception.status_code, 503)
            with self.assertRaises(HTTPException) as raised:
                main.reset_transaction_category_override("old", ITEM_ID, self.user)
            self.assertEqual(raised.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
