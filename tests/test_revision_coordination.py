import importlib
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_supabase_sync_postgres as pgtest


USER_ID = "00000000-0000-0000-0000-000000000001"
ITEM_ID = "00000000-0000-0000-0000-000000000002"


class RevisionSQLiteTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {
            "PLAID_ENV": "sandbox", "DASHBOARD_PLAID_ENV": "sandbox",
            "SUPABASE_URL": "http://127.0.0.1:9", "SUPABASE_USER_ID": USER_ID,
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic", "SUPABASE_ANON_KEY": "synthetic",
            "PLAID_CLIENT_ID": "synthetic", "PLAID_SECRET": "synthetic",
        }))
        self.stack.enter_context(patch(
            "socket.socket.connect", side_effect=AssertionError("Network is forbidden.")
        ))
        self.stack.enter_context(patch(
            "socket.socket.connect_ex", side_effect=AssertionError("Network is forbidden.")
        ))
        self.db = importlib.import_module("app.database")
        self.replication = importlib.import_module("app.sqlite_replication")
        self.supabase = importlib.import_module("app.supabase_client")
        auth = importlib.import_module("app.auth")
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(self.db, "DB_NAME", str(Path(temp) / "replica.db")))
        self.stack.enter_context(patch.object(self.db, "PLAID_SYNC_TOMBSTONES_ENABLED", True))
        self.stack.enter_context(patch.object(self.db, "PLAID_SYNC_REVISIONS_ENABLED", True))
        self.stack.enter_context(patch.object(self.db, "SUPABASE_USER_ID", USER_ID))
        self.stack.enter_context(patch.object(self.supabase, "PLAID_SYNC_REVISIONS_ENABLED", True))
        self.stack.enter_context(patch.object(self.replication, "get_supabase_user_id", return_value=USER_ID))
        self.revision = 5
        self.rows = [{
            "item_id": ITEM_ID, "transaction_id": "synthetic",
            "account_id": "account", "account_environment": "sandbox",
            "merchant": "Synthetic", "amount": 10, "date": "2026-10-01",
            "category": "FOOD_AND_DRINK", "custom_category": None,
            "excluded_from_dashboard": False, "pending": False, "plaid_removed": False,
        }]
        self.stack.enter_context(patch.object(
            self.replication, "get_sqlite_replica_snapshot", side_effect=self.snapshot
        ))
        self.read_revision = self.stack.enter_context(patch.object(
            self.supabase, "get_transaction_scope_revision",
            side_effect=lambda *_: self.revision,
        ))
        self.verify_revision = self.stack.enter_context(patch.object(
            self.replication, "get_transaction_scope_revision",
            side_effect=lambda *_: self.revision,
        ))
        self.remote = self.stack.enter_context(patch.object(
            self.replication, "apply_supabase_transaction_batch"
        ))
        self.db.create_tables()
        self.replication.initialize_sqlite_replication()
        self.user = auth.AuthenticatedUser(USER_ID, "synthetic-token")
        self.replication.reconcile_sqlite(self.user, "sandbox")

    def snapshot(self, user_id, environment):
        return {
            "user_id": user_id, "environment": environment,
            "revision": self.revision, "transactions": [dict(row) for row in self.rows],
        }

    def category(self):
        with closing(self.db.get_connection()) as conn:
            return conn.execute(
                "SELECT custom_category FROM transactions WHERE id = 'synthetic'"
            ).fetchone()[0]

    def test_remote_edit_invalidates_reads_and_reconciles_without_local_edits(self):
        self.revision += 1
        self.rows[0]["custom_category"] = "TRAVEL"
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(self.category(), "TRAVEL")
        self.assertEqual(self.db.get_dashboard_transactions(), [(10.0, "FOOD_AND_DRINK", "TRAVEL", None, None, None)])

    def test_independent_local_and_remote_edits_fail_closed(self):
        with closing(self.db.get_connection()) as conn, conn:
            conn.execute("UPDATE transactions SET custom_category = 'MEDICAL'")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.revision += 1
        self.rows[0]["custom_category"] = "TRAVEL"
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(self.category(), "MEDICAL")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()

    def test_snapshot_race_rolls_back_and_retry_succeeds(self):
        self.rows[0]["amount"] = 20
        self.revision += 1
        self.verify_revision.return_value = None
        self.verify_revision.side_effect = lambda *_: self.revision + 1
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(self.user, "sandbox")
        with closing(self.db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT amount FROM transactions").fetchone()[0], 10)
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.verify_revision.side_effect = lambda *_: self.revision
        self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(self.db.get_dashboard_transactions()[0][0], 20)

    def test_revision_change_during_read_rejects_the_snapshot(self):
        self.read_revision.side_effect = [self.revision, self.revision + 1]
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()

    def test_unavailable_revision_and_legacy_writers_fail_closed(self):
        self.read_revision.side_effect = self.supabase.SupabaseWriteError("offline")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_recent_transactions()
        value = {"added": [], "modified": [], "removed": [], "next_cursor": "next"}
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.commit_and_replicate(
                self.user, ITEM_ID, "sandbox", str(uuid4()), None, value
            )
        self.remote.assert_not_called()
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.save_transaction("x", "x", 1, "2026-10-01", "TRAVEL")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.update_transaction_category("synthetic", ITEM_ID, "TRAVEL")
        with self.assertRaises(self.supabase.SupabaseWriteError):
            self.supabase.update_supabase_transaction_category(
                USER_ID, "token", "synthetic", ITEM_ID, "TRAVEL"
            )

    def test_local_tombstone_write_invalidates_the_marker(self):
        with closing(self.db.get_connection()) as conn, conn:
            conn.execute("UPDATE sync_transaction_state SET plaid_removed = 1")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(self.user, "sandbox")

    def test_newer_local_transaction_values_are_not_overwritten(self):
        with closing(self.db.get_connection()) as conn, conn:
            conn.execute("UPDATE transactions SET amount = 99 WHERE id = 'synthetic'")
        self.revision += 1
        self.rows[0]["amount"] = 20
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.reconcile_sqlite(self.user, "sandbox")
        with closing(self.db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT amount FROM transactions").fetchone()[0], 99)

    def test_category_rpc_sends_expected_revision_and_checks_receipt(self):
        class Client:
            def rpc(self, name, params):
                self.name, self.params = name, params
                return SimpleNamespace(execute=lambda: SimpleNamespace(data={"category_revision": 4}))

        client = Client()
        with patch.object(self.supabase, "get_supabase_user_client", return_value=client):
            result = self.supabase.compare_and_set_supabase_category(
                "synthetic-token", "operation", ITEM_ID, "sandbox", "synthetic", 3, "TRAVEL"
            )
        self.assertEqual(result, 4)
        self.assertEqual(client.name, "compare_and_set_transaction_category")
        self.assertEqual(client.params["p_expected_revision"], 3)
        self.assertEqual(client.params["p_environment"], "sandbox")

    def test_lost_batch_response_recovers_but_requires_verified_reconciliation(self):
        batch_id = str(uuid4())
        value = {"added": [], "modified": [], "removed": [], "next_cursor": "next"}
        attempts = []

        def commit(*args):
            attempts.append(args[0])
            if len(attempts) == 1:
                self.revision += 1
                raise TimeoutError("response lost after synthetic commit")

        self.remote.side_effect = commit
        with self.assertRaises(TimeoutError):
            self.replication.commit_and_replicate(self.user, ITEM_ID, "sandbox", batch_id, None, value)
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.replication.recover_sqlite_batch(self.user, batch_id)
        self.assertEqual(attempts, [batch_id, batch_id])
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.replication.reconcile_sqlite(self.user, "sandbox")
        self.assertEqual(len(self.db.get_dashboard_transactions()), 1)

    def test_local_edit_during_remote_commit_is_never_overwritten(self):
        batch_id = str(uuid4())
        value = {"added": [], "modified": [{
            "transaction_id": "synthetic", "account_id": "account", "amount": 20,
            "date": "2026-10-01", "pending": False,
        }], "removed": [], "next_cursor": "next"}

        def commit(*_args):
            with closing(self.db.get_connection()) as conn, conn:
                conn.execute("UPDATE transactions SET amount = 99 WHERE id = 'synthetic'")

        self.remote.side_effect = commit
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.commit_and_replicate(self.user, ITEM_ID, "sandbox", batch_id, None, value)
        with closing(self.db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT amount FROM transactions").fetchone()[0], 99)
        with self.assertRaises(self.replication.ReplicationError):
            self.replication.recover_sqlite_batch(self.user, batch_id)
        self.remote.assert_called_once()


class RevisionPostgresTests(unittest.TestCase):
    command = pgtest.SupabaseSyncPostgresTests.__dict__["command"]
    execute = pgtest.SupabaseSyncPostgresTests.__dict__["execute"]
    execute_file = pgtest.SupabaseSyncPostgresTests.__dict__["execute_file"]
    stop_cluster = pgtest.SupabaseSyncPostgresTests.__dict__["stop_cluster"]
    setUp = pgtest.SupabaseSyncPostgresTests.setUp
    seed_transaction = pgtest.SupabaseSyncPostgresTests.seed_transaction
    apply_sql = pgtest.SupabaseSyncPostgresTests.apply_sql
    cursor = pgtest.SupabaseSyncPostgresTests.cursor

    @classmethod
    def setUpClass(cls):
        pgtest.SupabaseSyncPostgresTests.setUpClass.__func__(cls)
        cls.execute_file(pgtest.MIGRATIONS / "20261217210000_revision_checked_sync.sql")
        cls.execute("""
            CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql
            AS $$ SELECT NULLIF(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
        """)

    def revision(self, user=None, environment="sandbox"):
        return int(self.execute(
            f"SELECT public.get_transaction_scope_revision('{user or self.user}', '{environment}');"
        ).stdout.strip())

    def category_edit(self, operation, expected, category, *, user=None, item=None,
                      environment="sandbox", transaction="target", check=True):
        value = "NULL" if category is None else "'" + category + "'"
        return self.execute(
            f"SET ROLE authenticated; SET request.jwt.claim.sub = '{user or self.user}'; "
            f"SELECT public.compare_and_set_transaction_category('{operation}', "
            f"'{item or self.item}', '{environment}', '{transaction}', {expected}, {value});",
            check=check,
        )

    def test_revision_scope_and_failed_batch_rollback(self):
        self.seed_transaction("target", override="MEDICAL")
        before = self.revision()
        self.assertEqual(self.revision(environment="production"), 0)
        result = self.execute(self.apply_sql(
            [pgtest.transaction("new"), pgtest.transaction("bad", account="missing")], [], []
        ), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.cursor(), "cursor-start")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id = '{self.item}';"
        ).stdout.strip(), "1")
        self.execute(self.apply_sql([pgtest.transaction("new")], [], []))
        self.assertGreater(self.revision(), before)
        self.assertEqual(self.revision(environment="production"), 0)

    def test_category_cas_receipt_retry_conflict_and_tombstone(self):
        self.seed_transaction("target")
        operation = str(uuid4())
        before = self.revision()
        first = self.category_edit(operation, 0, "TRAVEL")
        self.assertIn('"category_revision": 1', first.stdout)
        after = self.revision()
        self.assertGreater(after, before)
        self.assertEqual(self.category_edit(operation, 0, "TRAVEL").stdout, first.stdout)
        self.assertEqual(self.revision(), after)
        conflict = self.category_edit(str(uuid4()), 0, "MEDICAL", check=False)
        self.assertIn("Category revision conflict", conflict.stderr)
        mismatch = self.category_edit(operation, 0, "MEDICAL", check=False)
        self.assertIn("Category operation ID conflict", mismatch.stderr)
        self.execute(self.apply_sql([], [], [{"transaction_id": "target"}]))
        self.assertEqual(self.category_edit(operation, 0, "TRAVEL").stdout, first.stdout)
        self.assertNotEqual(self.category_edit(str(uuid4()), 1, None, check=False).returncode, 0)
        self.assertEqual(self.execute(
            f"SELECT custom_category FROM public.transactions WHERE item_id = '{self.item}';"
        ).stdout.strip(), "TRAVEL")

    def test_competing_edits_allow_exactly_one_winner(self):
        self.seed_transaction("target")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda category: self.category_edit(str(uuid4()), 0, category, check=False),
                ("MEDICAL", "TRAVEL"),
            ))
        self.assertEqual(sum(result.returncode == 0 for result in results), 1)
        self.assertIn("Category revision conflict", next(r.stderr for r in results if r.returncode))

    def test_category_authorization_and_direct_update_denied(self):
        self.seed_transaction("target")
        other = str(uuid4())
        self.execute(f"INSERT INTO auth.users (id) VALUES ('{other}');")
        for kwargs in ({"user": other}, {"environment": "production"}, {"item": str(uuid4())}):
            self.assertNotEqual(
                self.category_edit(str(uuid4()), 0, "TRAVEL", check=False, **kwargs).returncode, 0
            )
        direct = self.execute(
            f"SET ROLE authenticated; SET request.jwt.claim.sub = '{self.user}'; "
            f"UPDATE public.transactions SET custom_category = 'TRAVEL' "
            f"WHERE item_id = '{self.item}';", check=False,
        )
        self.assertNotEqual(direct.returncode, 0)
        self.assertIn("permission denied", direct.stderr)
        self.assertNotEqual(self.execute(
            "SET ROLE authenticated; SELECT * FROM public.transaction_scope_revisions;",
            check=False,
        ).returncode, 0)
        self.assertNotEqual(self.execute(
            f"SET ROLE authenticated; SELECT public.get_transaction_scope_revision('{self.user}', 'sandbox');",
            check=False,
        ).returncode, 0)

    def test_invalid_category_rolls_back_revision_and_receipt(self):
        self.seed_transaction("target")
        before = self.revision()
        operation = str(uuid4())
        self.assertNotEqual(self.category_edit(operation, 0, "INVALID", check=False).returncode, 0)
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.category_edit_receipts WHERE operation_id = '{operation}';"
        ).stdout.strip(), "0")
        self.assertIn('"category_revision": 1', self.category_edit(operation, 0, "TRAVEL").stdout)

    def test_pending_override_and_snapshot_revision(self):
        self.seed_transaction("pending", override="MEDICAL", pending=True)
        self.execute(self.apply_sql(
            [pgtest.transaction("posted", pending_transaction_id="pending")],
            [], [{"transaction_id": "pending"}],
        ))
        result = self.execute(
            f"SELECT public.get_sqlite_replica_snapshot('{self.user}', 'sandbox');"
        ).stdout
        snapshot = json.loads(result)
        self.assertEqual(snapshot["revision"], self.revision())
        rows = {row["transaction_id"]: row for row in snapshot["transactions"]}
        self.assertEqual(rows["posted"]["custom_category"], "MEDICAL")
        self.assertEqual(rows["posted"]["category_revision"], 1)
        self.assertTrue(rows["pending"]["plaid_removed"])

    def test_postgres_and_sqlite_lost_response_and_remote_edit_recovery(self):
        self.seed_transaction("pending", override="MEDICAL", pending=True)
        database = importlib.import_module("app.database")
        replication = importlib.import_module("app.sqlite_replication")
        supabase = importlib.import_module("app.supabase_client")
        auth = importlib.import_module("app.auth")
        calls = []

        def snapshot(user_id, environment):
            self.assertEqual((user_id, environment), (self.user, "sandbox"))
            return json.loads(self.execute(
                f"SELECT public.get_sqlite_replica_snapshot('{self.user}', 'sandbox');"
            ).stdout)

        def revision(user_id, environment):
            self.assertEqual(user_id, self.user)
            return self.revision(environment=environment)

        def commit(batch_id, user_id, item_id, environment, expected_cursor, value):
            self.assertEqual((user_id, item_id, environment), (self.user, self.item, "sandbox"))
            self.execute(self.apply_sql(
                value["added"], value["modified"], value["removed"],
                expected=expected_cursor, next_cursor=value["next_cursor"], batch_id=batch_id,
            ))
            calls.append(batch_id)
            if len(calls) == 1:
                raise TimeoutError("synthetic response lost after PostgreSQL commit")

        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("Network forbidden")))
            stack.enter_context(patch("socket.socket.connect_ex", side_effect=AssertionError("Network forbidden")))
            stack.enter_context(patch.object(database, "DB_NAME", str(Path(temp) / "replica.db")))
            stack.enter_context(patch.object(database, "PLAID_SYNC_TOMBSTONES_ENABLED", True))
            stack.enter_context(patch.object(database, "PLAID_SYNC_REVISIONS_ENABLED", True))
            stack.enter_context(patch.object(database, "SUPABASE_USER_ID", self.user))
            stack.enter_context(patch.object(replication, "get_supabase_user_id", return_value=self.user))
            stack.enter_context(patch.object(replication, "get_sqlite_replica_snapshot", side_effect=snapshot))
            stack.enter_context(patch.object(replication, "get_transaction_scope_revision", side_effect=revision))
            stack.enter_context(patch.object(supabase, "get_transaction_scope_revision", side_effect=revision))
            stack.enter_context(patch.object(replication, "apply_supabase_transaction_batch", side_effect=commit))
            database.create_tables()
            replication.initialize_sqlite_replication()
            user = auth.AuthenticatedUser(self.user, "synthetic-token")
            replication.reconcile_sqlite(user, "sandbox")

            self.category_edit(str(uuid4()), 0, "TRAVEL", transaction="pending")
            with self.assertRaises(database.ReplicaStaleError):
                database.get_dashboard_transactions()
            replication.reconcile_sqlite(user, "sandbox")
            self.assertEqual(database.get_dashboard_transactions()[0][2], "TRAVEL")

            batch_id = str(uuid4())
            batch = {
                "added": [pgtest.transaction("posted", pending_transaction_id="pending")],
                "modified": [], "removed": [{"transaction_id": "pending"}],
                "next_cursor": "cursor-end",
            }
            with self.assertRaises(TimeoutError):
                replication.commit_and_replicate(user, self.item, "sandbox", batch_id, "cursor-start", batch)
            replication.recover_sqlite_batch(user, batch_id)
            self.assertEqual(calls, [batch_id, batch_id])
            with self.assertRaises(database.ReplicaStaleError):
                database.get_dashboard_transactions()
            replication.reconcile_sqlite(user, "sandbox")
            self.assertEqual(database.get_dashboard_transactions(), [(12.5, "FOOD_AND_DRINK", "TRAVEL", None)])


if __name__ == "__main__":
    unittest.main()
