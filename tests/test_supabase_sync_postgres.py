import asyncio
import importlib
import json
import os
import secrets
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = ROOT / "supabase" / "migrations"
MIGRATION_FILES = (
    "20261212204500_create_profiles_and_transactions.sql",
    "20261214203000_durable_plaid_item_secrets.sql",
    "20261214205500_grant_dashboard_environment_filter.sql",
    "20261215165500_transaction_category_overrides.sql",
    "20261215220000_connected_institution_management.sql",
    "20261217010000_local_only_item_archive.sql",
    "20261217180000_atomic_plaid_sync_batches.sql",
    "20261224083000_preserve_plaid_transaction_metadata.sql",
)


def transaction(transaction_id, account="account", **changes):
    return {
        "transaction_id": transaction_id,
        "account_id": account,
        "merchant_name": "Synthetic merchant",
        "amount": 12.50,
        "date": "2026-12-01",
        "pending": False,
        "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
        **changes,
    }


class SupabaseSyncPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configured = os.environ.get("TEST_POSTGRES_BIN")
        if not configured:
            raise unittest.SkipTest("TEST_POSTGRES_BIN must point to local PostgreSQL binaries.")
        cls.bin_dir = Path(configured).resolve()
        suffix = ".exe" if os.name == "nt" else ""
        cls.initdb = cls.bin_dir / ("initdb" + suffix)
        cls.pg_ctl = cls.bin_dir / ("pg_ctl" + suffix)
        cls.psql = cls.bin_dir / ("psql" + suffix)
        if not all(path.is_file() for path in (cls.initdb, cls.pg_ctl, cls.psql)):
            raise unittest.SkipTest("Local PostgreSQL server tools are unavailable.")

        cls.temp = tempfile.TemporaryDirectory(prefix="olli-sync-postgres-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.data_dir = Path(cls.temp.name) / "data"
        password_file = Path(cls.temp.name) / "password"
        password = secrets.token_urlsafe(32)
        password_file.write_text(password, encoding="utf-8")
        cls.env = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith("PG")}
        cls.env.update({
            "PGPASSWORD": password,
            "PGCONNECT_TIMEOUT": "3",
            "PGSSLMODE": "disable",
        })
        init = subprocess.run(
            [str(cls.initdb), "-D", str(cls.data_dir), "-U", "olli_test",
             "--auth=scram-sha-256", "--pwfile", str(password_file),
             "--encoding=UTF8", "--locale=C"],
            env=cls.env, capture_output=True, text=True, timeout=60,
        )
        password_file.unlink()
        if init.returncode:
            raise unittest.SkipTest("Could not initialize an isolated PostgreSQL cluster.")
        cls.addClassCleanup(cls.stop_cluster)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        start = subprocess.run(
            [str(cls.pg_ctl), "-D", str(cls.data_dir), "-l", str(Path(cls.temp.name) / "server.log"),
             "-w", "-t", "30", "-o", f"-h 127.0.0.1 -p {cls.port}", "start"],
            env=cls.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45,
        )
        if start.returncode:
            raise unittest.SkipTest("Could not start an isolated PostgreSQL cluster.")
        actual_dir = cls.execute("SHOW data_directory;").stdout.strip()
        if Path(actual_dir).resolve() != cls.data_dir.resolve():
            raise RuntimeError("PostgreSQL did not start with the disposable data directory.")

        cls.execute("""
            CREATE ROLE anon NOLOGIN;
            CREATE ROLE authenticated NOLOGIN;
            CREATE ROLE service_role NOLOGIN BYPASSRLS;
            CREATE SCHEMA auth;
            CREATE TABLE auth.users (id uuid PRIMARY KEY);
            CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql AS 'SELECT NULL::uuid';
        """)
        for migration in MIGRATION_FILES:
            cls.execute_file(MIGRATIONS / migration)

    @classmethod
    def stop_cluster(cls):
        if (cls.data_dir / "postmaster.pid").exists():
            stopped = subprocess.run(
                [str(cls.pg_ctl), "-D", str(cls.data_dir), "-w", "-t", "30", "stop"],
                env=cls.env, capture_output=True, text=True,
            )
            if stopped.returncode:
                raise RuntimeError("Could not stop the isolated PostgreSQL cluster.")

    @classmethod
    def command(cls):
        return [
            str(cls.psql), "-X", "-qAt", "-h", "127.0.0.1", "-p", str(cls.port),
            "-U", "olli_test", "-d", "postgres", "-v", "ON_ERROR_STOP=1",
        ]

    @classmethod
    def execute(cls, sql, check=True):
        result = subprocess.run(
            cls.command() + ["-c", sql], env=cls.env, capture_output=True,
            text=True, timeout=30,
        )
        if check and result.returncode:
            raise RuntimeError(f"Disposable PostgreSQL query failed: {result.stderr}")
        return result

    @classmethod
    def execute_file(cls, path):
        result = subprocess.run(
            cls.command() + ["-f", str(path)], env=cls.env, capture_output=True,
            text=True, timeout=30,
        )
        if result.returncode:
            raise RuntimeError(f"Disposable migration {path.name} failed: {result.stderr}")
        return result

    def setUp(self):
        self.user = str(uuid4())
        self.item = str(uuid4())
        self.account = str(uuid4())
        self.execute(f"""
            INSERT INTO auth.users (id) VALUES ('{self.user}');
            INSERT INTO public.plaid_items
                (id, user_id, plaid_item_id, environment, status, sync_cursor)
            VALUES ('{self.item}', '{self.user}', 'item-{self.item}',
                    'sandbox', 'active', 'cursor-start');
            INSERT INTO public.accounts
                (id, user_id, item_id, plaid_account_id, name, type)
            VALUES ('{self.account}', '{self.user}', '{self.item}',
                    'account', 'Synthetic account', 'depository');
        """)

    def apply_sql(self, added, modified, removed, expected="cursor-start",
                  next_cursor="cursor-end", user=None, item=None, environment="sandbox",
                  batch_id=None):
        def literal(value):
            return "NULL" if value is None else "'" + value.replace("'", "''") + "'"

        arrays = [
            "'" + json.dumps(value).replace("'", "''") + "'::jsonb"
            for value in (added, modified, removed)
        ]
        return (
            "SELECT public.apply_plaid_sync_batch("
            f"{literal(batch_id or str(uuid4()))}::uuid, "
            f"{literal(user or self.user)}::uuid, {literal(item or self.item)}::uuid, "
            f"{literal(environment)}, {literal(expected)}, {literal(next_cursor)}, "
            + ", ".join(arrays) + ");"
        )

    def seed_transaction(self, transaction_id, *, override=None, pending=False, account=None):
        category = "NULL" if override is None else "'" + override + "'"
        self.execute(f"""
            INSERT INTO public.transactions
                (user_id, item_id, account_id, plaid_transaction_id, amount,
                 transaction_date, category, pending, custom_category)
            VALUES ('{self.user}', '{self.item}', '{account or self.account}',
                    '{transaction_id}', 5, '2026-11-30', 'FOOD_AND_DRINK',
                    {str(pending).lower()}, {category});
        """)

    def cursor(self):
        return self.execute(
            f"SELECT sync_cursor FROM public.plaid_items WHERE id = '{self.item}';"
        ).stdout.strip()

    def test_batch_applies_changes_preserving_overrides_and_tombstones(self):
        self.seed_transaction("modified", override="TRAVEL")
        self.execute(f"""
            UPDATE public.transactions SET excluded_from_dashboard = true
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'modified';
        """)
        self.seed_transaction("removed", override="MEDICAL")
        self.seed_transaction("pending", override="TRAVEL", pending=True)
        self.seed_transaction("pending-existing", override="TRAVEL", pending=True)
        self.seed_transaction("posted-existing", override="MEDICAL")
        added = [
            transaction("new"),
            transaction("posted", pending_transaction_id="pending"),
            transaction("posted-existing", pending_transaction_id="pending-existing"),
        ]
        modified = [transaction("modified", amount=18)]
        removed = [{"transaction_id": value} for value in (
            "removed", "pending", "pending-existing", "unknown"
        )]
        result = self.execute(self.apply_sql(added, modified, removed))
        self.assertEqual(result.stdout.strip(), "applied")
        self.assertEqual(self.cursor(), "cursor-end")
        rows = self.execute(f"""
            SELECT plaid_transaction_id || ':' || amount::text || ':'
                || COALESCE(custom_category, '-') || ':' || plaid_removed::text
            FROM public.transactions WHERE item_id = '{self.item}'
            ORDER BY plaid_transaction_id;
        """).stdout.splitlines()
        self.assertEqual(rows, [
            "modified:18.00:TRAVEL:false",
            "new:12.50:-:false",
            "pending:5.00:TRAVEL:true",
            "pending-existing:5.00:TRAVEL:true",
            "posted:12.50:TRAVEL:false",
            "posted-existing:12.50:MEDICAL:false",
            "removed:5.00:MEDICAL:true",
        ])
        self.assertEqual(self.execute(f"""
            SELECT excluded_from_dashboard::text FROM public.transactions
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'modified';
        """).stdout.strip(), "true")

        stale = self.execute(self.apply_sql(added, modified, removed), check=False)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("cursor conflict", stale.stderr)
        repeated = self.execute(
            self.apply_sql(added, modified, removed, expected="cursor-end", next_cursor="cursor-next")
        )
        self.assertEqual(repeated.stdout.strip(), "applied")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id = '{self.item}';"
        ).stdout.strip(), "7")
        self.assertEqual(self.execute(f"""
            SELECT custom_category FROM public.transactions
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'posted-existing';
        """).stdout.strip(), "MEDICAL")

    def test_batch_failure_rolls_back_rows_and_cursor(self):
        added = [transaction("would-insert"), transaction("bad", account="unknown")]
        batch_id = str(uuid4())
        result = self.execute(self.apply_sql(added, [], [], batch_id=batch_id), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("account not found", result.stderr)
        self.assertEqual(self.cursor(), "cursor-start")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id = '{self.item}';"
        ).stdout.strip(), "0")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.plaid_sync_batch_receipts WHERE batch_id = '{batch_id}';"
        ).stdout.strip(), "0")
        invalid = [transaction("would-insert"), transaction("bad", amount="invalid")]
        result = self.execute(self.apply_sql(invalid, [], []), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.cursor(), "cursor-start")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id = '{self.item}';"
        ).stdout.strip(), "0")

    def test_metadata_is_inserted_updated_and_overrides_survive(self):
        self.seed_transaction("modified", override="TRAVEL")
        self.execute(self.apply_sql([
            transaction("new", plaid_metadata={
                "name": "Zelle transfer",
                "original_description": "ZELLE TO RECIPIENT",
                "payment_meta": {
                    "payee": "Recipient",
                    "payer": None,
                    "payment_method": "Zelle",
                },
                "counterparties": [{
                    "name": "Recipient",
                    "entity_id": "recipient-entity",
                    "confidence_level": "HIGH",
                }],
            }),
        ], [
            transaction("modified", plaid_metadata={
                "original_description": "UPDATED DESCRIPTION",
            }),
        ], []))

        rows = self.execute(f"""
            SELECT plaid_transaction_id,
                   plaid_metadata->>'original_description',
                   COALESCE(custom_category, '-')
            FROM public.transactions
            WHERE item_id = '{self.item}'
              AND plaid_transaction_id IN ('new', 'modified')
            ORDER BY plaid_transaction_id;
        """).stdout.strip().splitlines()
        self.assertEqual(rows, [
            "modified|UPDATED DESCRIPTION|TRAVEL",
            "new|ZELLE TO RECIPIENT|-",
        ])

    def test_missing_modified_metadata_preserves_existing_metadata(self):
        self.seed_transaction("modified", override="TRAVEL")
        self.execute(f"""
            UPDATE public.transactions
            SET plaid_metadata = '{{\"original_description\":\"EXISTING\"}}'::jsonb
            WHERE item_id = '{self.item}'
              AND plaid_transaction_id = 'modified';
        """)

        self.execute(self.apply_sql([], [transaction("modified")], []))

        row = self.execute(f"""
            SELECT plaid_metadata->>'original_description',
                   custom_category
            FROM public.transactions
            WHERE item_id = '{self.item}'
              AND plaid_transaction_id = 'modified';
        """).stdout.strip()
        self.assertEqual(row, "EXISTING|TRAVEL")

    def test_metadata_write_failure_rolls_back_rows_and_cursor(self):
        batch_id = str(uuid4())
        invalid_metadata = transaction("invalid", plaid_metadata="not-an-object")
        result = self.execute(
            self.apply_sql([invalid_metadata], [], [], batch_id=batch_id),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid added or modified", result.stderr)
        self.assertEqual(self.cursor(), "cursor-start")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id = '{self.item}';"
        ).stdout.strip(), "0")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.plaid_sync_batch_receipts WHERE batch_id = '{batch_id}';"
        ).stdout.strip(), "0")

    def test_receipt_replays_after_commit_and_rejects_changed_payload(self):
        batch_id = str(uuid4())
        original = self.apply_sql([transaction("one")], [], [], batch_id=batch_id)
        self.assertEqual(self.execute(original).stdout.strip(), "applied")
        self.assertEqual(self.execute(original).stdout.strip(), "applied")
        changed = self.execute(
            self.apply_sql([transaction("different")], [], [], batch_id=batch_id), check=False
        )
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn("batch ID conflict", changed.stderr)
        self.assertEqual(self.cursor(), "cursor-end")
        self.assertEqual(self.execute(f"""
            SELECT plaid_transaction_id FROM public.transactions WHERE item_id = '{self.item}';
        """).stdout.strip(), "one")
        self.assertEqual(self.execute(f"""
            SELECT count(*) FROM public.plaid_sync_batch_receipts WHERE batch_id = '{batch_id}';
        """).stdout.strip(), "1")
        other_item = str(uuid4())
        self.execute(f"""
            INSERT INTO public.plaid_items
                (id, user_id, plaid_item_id, environment, status, sync_cursor)
            VALUES ('{other_item}', '{self.user}', 'item-{other_item}',
                    'sandbox', 'active', 'cursor-start');
        """)
        conflict = self.execute(
            self.apply_sql([], [], [], item=other_item, batch_id=batch_id), check=False
        )
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("batch ID conflict", conflict.stderr)
        self.assertEqual(self.execute(f"""
            SELECT sync_cursor FROM public.plaid_items WHERE id = '{other_item}';
        """).stdout.strip(), "cursor-start")

    def test_snapshot_is_service_role_only_and_scoped(self):
        self.seed_transaction("own", override="TRAVEL")
        signature = "public.get_sqlite_replica_snapshot(uuid,text)"
        result = self.execute(f"""
            SELECT has_function_privilege('anon', '{signature}', 'EXECUTE'),
                   has_function_privilege('authenticated', '{signature}', 'EXECUTE'),
                   has_function_privilege('service_role', '{signature}', 'EXECUTE'),
                   has_table_privilege('authenticated', 'public.plaid_sync_batch_receipts', 'SELECT'),
                   has_table_privilege('authenticated', 'public.plaid_sync_batch_receipts', 'INSERT');
        """)
        self.assertEqual(result.stdout.strip(), "f|f|t|f|f")
        snapshot = json.loads(self.execute(f"""
            SET ROLE service_role;
            SELECT public.get_sqlite_replica_snapshot('{self.user}', 'sandbox');
        """).stdout.strip())
        self.assertEqual(snapshot["user_id"], self.user)
        self.assertEqual(snapshot["environment"], "sandbox")
        self.assertEqual([row["transaction_id"] for row in snapshot["transactions"]], ["own"])
        self.assertEqual(snapshot["transactions"][0]["custom_category"], "TRAVEL")
        empty = json.loads(self.execute(f"""
            SELECT public.get_sqlite_replica_snapshot('{self.user}', 'production');
        """).stdout.strip())
        self.assertEqual(empty["transactions"], [])

    def test_receipt_replay_does_not_rewind_a_later_cursor(self):
        batch_id = str(uuid4())
        first = self.apply_sql([transaction("first")], [], [], batch_id=batch_id)
        self.execute(first)
        self.execute(self.apply_sql(
            [transaction("second")], [], [],
            expected="cursor-end", next_cursor="cursor-later",
        ))
        self.assertEqual(self.execute(first).stdout.strip(), "applied")
        self.assertEqual(self.cursor(), "cursor-later")
        self.assertEqual(self.execute(f"""
            SELECT plaid_transaction_id FROM public.transactions
            WHERE item_id = '{self.item}' ORDER BY plaid_transaction_id;
        """).stdout.splitlines(), ["first", "second"])

    def test_sqlite_recovers_lost_response_against_postgres_receipt(self):
        synthetic = {
            "PLAID_ENV": "sandbox", "DASHBOARD_PLAID_ENV": "sandbox",
            "DASHBOARD_DATA_SOURCE": "sqlite", "PLAID_SYNC_TOMBSTONES_ENABLED": "true",
            "PLAID_CLIENT_ID": "synthetic", "PLAID_SECRET": "synthetic",
            "PLAID_SANDBOX_CLIENT_ID": "synthetic", "PLAID_SANDBOX_SECRET": "synthetic",
            "PLAID_DEVELOPMENT_CLIENT_ID": "synthetic", "PLAID_DEVELOPMENT_SECRET": "synthetic",
            "PLAID_PRODUCTION_CLIENT_ID": "synthetic", "PLAID_PRODUCTION_SECRET": "synthetic",
            "SUPABASE_URL": "http://127.0.0.1:9", "SUPABASE_ANON_KEY": "synthetic",
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic", "SUPABASE_USER_ID": self.user,
            "PLAID_TOKEN_ENCRYPTION_KEY": "synthetic",
        }
        with tempfile.TemporaryDirectory(prefix="olli-sync-replica-") as temp, \
             patch.dict(os.environ, synthetic), \
             patch("socket.socket.connect", side_effect=AssertionError("Network forbidden")), \
             patch("socket.socket.connect_ex", side_effect=AssertionError("Network forbidden")):
            database = importlib.import_module("app.database")
            replication = importlib.import_module("app.sqlite_replication")
            auth = importlib.import_module("app.auth")
            calls = []

            def snapshot(user_id, environment):
                self.assertEqual((user_id, environment), (self.user, "sandbox"))
                return json.loads(self.execute(
                    f"SET ROLE service_role; SELECT public.get_sqlite_replica_snapshot("
                    f"'{self.user}', 'sandbox');"
                ).stdout.strip())

            def commit(batch_id, user_id, item_id, environment, expected_cursor, changes):
                self.assertEqual((user_id, item_id, environment),
                                 (self.user, self.item, "sandbox"))
                result = self.execute(self.apply_sql(
                    changes["added"], changes["modified"], changes["removed"],
                    expected=expected_cursor, next_cursor=changes["next_cursor"],
                    batch_id=batch_id,
                ))
                self.assertEqual(result.stdout.strip(), "applied")
                calls.append(batch_id)
                if len(calls) == 1:
                    raise TimeoutError("synthetic response lost after commit")

            with patch.object(database, "DB_NAME", str(Path(temp) / "replica.db")), \
                 patch.object(database, "PLAID_SYNC_TOMBSTONES_ENABLED", True), \
                 patch.object(database, "SUPABASE_USER_ID", self.user), \
                 patch.object(replication, "get_supabase_user_id", return_value=self.user), \
                 patch.object(replication, "get_sqlite_replica_snapshot", side_effect=snapshot), \
                 patch.object(replication, "apply_supabase_transaction_batch", side_effect=commit):
                database.create_tables()
                replication.initialize_sqlite_replication()
                user = auth.AuthenticatedUser(self.user, "synthetic-token")
                replication.reconcile_sqlite(user, "sandbox")
                batch_id = str(uuid4())
                batch = {
                    "added": [transaction("one")], "modified": [], "removed": [],
                    "next_cursor": "cursor-end",
                }
                with self.assertRaises(TimeoutError):
                    replication.commit_and_replicate(
                        user, self.item, "sandbox", batch_id, "cursor-start", batch
                    )
                with self.assertRaises(database.ReplicaStaleError):
                    database.get_dashboard_transactions()
                replication.recover_sqlite_batch(user, batch_id)
                replication.reconcile_sqlite(user, "sandbox")
                self.assertEqual(calls, [batch_id, batch_id])
                self.assertEqual(self.cursor(), "cursor-end")
                self.assertEqual(database.get_dashboard_transactions(), [
                    (12.5, "FOOD_AND_DRINK", None)
                ])
                self.assertEqual(self.execute(f"""
                    SELECT count(*) FROM public.plaid_sync_batch_receipts
                    WHERE batch_id = '{batch_id}';
                """).stdout.strip(), "1")

    def test_synthetic_route_recovers_paginated_batch_against_postgres(self):
        import httpx
        from fastapi import FastAPI, HTTPException

        self.seed_transaction("historic", override="TRAVEL")
        self.seed_transaction("pending", override="MEDICAL", pending=True)
        self.seed_transaction("modified", override="TRAVEL")
        self.seed_transaction("removed", override="MEDICAL")
        self.execute(f"""
            UPDATE public.transactions SET transaction_date = '2026-09-03'
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'historic';
        """)
        synthetic = {
            "PLAID_ENV": "sandbox", "DASHBOARD_PLAID_ENV": "sandbox",
            "DASHBOARD_DATA_SOURCE": "sqlite", "PLAID_SYNC_TOMBSTONES_ENABLED": "true",
            "PLAID_CLIENT_ID": "synthetic", "PLAID_SECRET": "synthetic",
            "PLAID_SANDBOX_CLIENT_ID": "synthetic", "PLAID_SANDBOX_SECRET": "synthetic",
            "PLAID_DEVELOPMENT_CLIENT_ID": "synthetic", "PLAID_DEVELOPMENT_SECRET": "synthetic",
            "PLAID_PRODUCTION_CLIENT_ID": "synthetic", "PLAID_PRODUCTION_SECRET": "synthetic",
            "SUPABASE_URL": "http://127.0.0.1:9", "SUPABASE_ANON_KEY": "synthetic",
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic", "SUPABASE_USER_ID": self.user,
            "PLAID_TOKEN_ENCRYPTION_KEY": "synthetic",
        }
        case = self
        loop = asyncio.new_event_loop()
        try:
            with tempfile.TemporaryDirectory(prefix="olli-route-replica-") as temp, \
                 patch.dict(os.environ, synthetic), \
                 patch("socket.socket.connect", side_effect=AssertionError("Network forbidden")), \
                 patch("socket.socket.connect_ex", side_effect=AssertionError("Network forbidden")):
                database = importlib.import_module("app.database")
                replication = importlib.import_module("app.sqlite_replication")
                collector = importlib.import_module("app.plaid_sync")
                supabase = importlib.import_module("app.supabase_client")
                auth = importlib.import_module("app.auth")

                class LocalRPC:
                    def __init__(self):
                        self.calls = []
                        self.lose_response = True

                    def rpc(self, name, params):
                        class Request:
                            def execute(request_self):
                                if name == "get_sqlite_replica_snapshot":
                                    case.assertEqual(params, {
                                        "p_user_id": case.user, "p_environment": "sandbox",
                                    })
                                    result = case.execute(
                                        f"SET ROLE service_role; SELECT "
                                        f"public.get_sqlite_replica_snapshot('{case.user}', 'sandbox');"
                                    )
                                    return SimpleNamespace(data=json.loads(result.stdout.strip()))
                                case.assertEqual(name, "apply_plaid_sync_batch")
                                case.assertEqual(
                                    (params["p_user_id"], params["p_item_id"], params["p_environment"]),
                                    (case.user, case.item, "sandbox"),
                                )
                                result = case.execute("SET ROLE service_role; " + case.apply_sql(
                                    params["p_added"], params["p_modified"], params["p_removed"],
                                    expected=params["p_expected_cursor"],
                                    next_cursor=params["p_next_cursor"], batch_id=params["p_batch_id"],
                                ))
                                self.calls.append(params["p_batch_id"])
                                if self.lose_response:
                                    self.lose_response = False
                                    raise TimeoutError("synthetic response lost after commit")
                                return SimpleNamespace(data=result.stdout.strip())
                        return Request()

                local_rpc = LocalRPC()
                with patch.object(database, "DB_NAME", str(Path(temp) / "replica.db")), \
                     patch.object(database, "PLAID_SYNC_TOMBSTONES_ENABLED", True), \
                     patch.object(database, "SUPABASE_USER_ID", self.user), \
                     patch.object(replication, "get_supabase_user_id", return_value=self.user), \
                     patch.object(supabase, "get_supabase_client", return_value=local_rpc):
                    database.create_tables()
                    replication.initialize_sqlite_replication()
                    user = auth.AuthenticatedUser(self.user, "synthetic-token")
                    replication.reconcile_sqlite(user, "sandbox")
                    pages = [
                        ("cursor-start", {
                            "added": [transaction("new")], "modified": [transaction("modified", amount=18)],
                            "removed": [], "next_cursor": "page-one", "has_more": True,
                        }),
                        ("page-one", {
                            "added": [transaction("posted", pending_transaction_id="pending")],
                            "modified": [], "removed": [
                                {"transaction_id": "pending"}, {"transaction_id": "removed"},
                            ], "next_cursor": "cursor-end", "has_more": False,
                        }),
                    ]
                    fetches = []

                    def fetch(token, environment, cursor=None):
                        self.assertEqual((token, environment), ("synthetic", "sandbox"))
                        expected, response = pages.pop(0)
                        self.assertEqual(cursor, expected)
                        fetches.append(cursor)
                        return response

                    app = FastAPI()

                    @app.post("/sync/{batch_id}")
                    def sync(batch_id: str):
                        try:
                            with closing(database.get_connection()) as conn:
                                prior = conn.execute(
                                    "SELECT 1 FROM sync_replication_batches WHERE batch_id = ?",
                                    (batch_id,),
                                ).fetchone()
                            if prior:
                                replication.recover_sqlite_batch(user, batch_id)
                            else:
                                cursor = case.cursor()
                                changes = collector.collect_transaction_updates(
                                    fetch, "synthetic", "sandbox", cursor
                                )
                                replication.commit_and_replicate(
                                    user, case.item, "sandbox", batch_id, cursor, changes
                                )
                            replication.reconcile_sqlite(user, "sandbox")
                        except (supabase.SupabaseWriteError, replication.ReplicationError) as error:
                            raise HTTPException(status_code=503, detail=str(error)) from error
                        return {"cursor": case.cursor()}

                    async def request(batch_id):
                        transport = httpx.ASGITransport(app=app)
                        async with httpx.AsyncClient(
                            transport=transport, base_url="http://test"
                        ) as client:
                            return await client.post(f"/sync/{batch_id}")

                    batch_id = str(uuid4())
                    self.assertEqual(loop.run_until_complete(request(batch_id)).status_code, 503)
                    self.assertEqual(self.cursor(), "cursor-end")
                    with self.assertRaises(database.ReplicaStaleError):
                        database.get_dashboard_transactions()
                    response = loop.run_until_complete(request(batch_id))
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"cursor": "cursor-end"})
                    self.assertEqual(fetches, ["cursor-start", "page-one"])
                    self.assertEqual(local_rpc.calls, [batch_id, batch_id])
                    rows = database.get_recent_transactions()
                    self.assertEqual(
                        {row[0] for row in rows}, {"historic", "modified", "new", "posted"}
                    )
                    self.assertEqual(next(row[6] for row in rows if row[0] == "posted"), "MEDICAL")
                    self.assertEqual(next(row[3] for row in rows if row[0] == "modified"), 18)
                    self.assertEqual(self.execute(f"""
                        SELECT count(*) FROM public.plaid_sync_batch_receipts
                        WHERE batch_id = '{batch_id}';
                    """).stdout.strip(), "1")
        finally:
            loop.close()

    def test_cursor_write_failure_rolls_back_upserts_removals_and_overrides(self):
        self.seed_transaction("pending", override="TRAVEL", pending=True)
        self.execute(f"""
            CREATE FUNCTION public.reject_test_cursor() RETURNS trigger
            LANGUAGE plpgsql AS $test$
            BEGIN
                IF NEW.id = '{self.item}' THEN
                    RAISE EXCEPTION 'synthetic cursor failure';
                END IF;
                RETURN NEW;
            END;
            $test$;
            CREATE TRIGGER reject_test_cursor BEFORE UPDATE OF sync_cursor
            ON public.plaid_items FOR EACH ROW EXECUTE FUNCTION public.reject_test_cursor();
        """)
        try:
            result = self.execute(self.apply_sql(
                [transaction("posted", pending_transaction_id="pending")], [],
                [{"transaction_id": "pending"}],
            ), check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("synthetic cursor failure", result.stderr)
            self.assertEqual(self.cursor(), "cursor-start")
            self.assertEqual(self.execute(f"""
                SELECT plaid_transaction_id || ':' || COALESCE(custom_category, '-')
                    || ':' || plaid_removed::text
                FROM public.transactions WHERE item_id = '{self.item}';
            """).stdout.splitlines(), ["pending:TRAVEL:false"])
        finally:
            self.execute("""
                DROP TRIGGER reject_test_cursor ON public.plaid_items;
                DROP FUNCTION public.reject_test_cursor();
            """)

    def test_removed_ids_are_scoped_to_the_requested_item(self):
        other_user, other_item, other_account = (str(uuid4()) for _ in range(3))
        self.execute(f"""
            INSERT INTO auth.users (id) VALUES ('{other_user}');
            INSERT INTO public.plaid_items
                (id, user_id, plaid_item_id, environment, status, sync_cursor)
            VALUES ('{other_item}', '{other_user}', 'other-{other_item}',
                    'production', 'active', 'other-cursor');
            INSERT INTO public.accounts
                (id, user_id, item_id, plaid_account_id, name, type)
            VALUES ('{other_account}', '{other_user}', '{other_item}',
                    'account', 'Other synthetic account', 'depository');
            INSERT INTO public.transactions
                (user_id, item_id, account_id, plaid_transaction_id, amount,
                 transaction_date, category, custom_category)
            VALUES ('{other_user}', '{other_item}', '{other_account}', 'shared',
                    5, '2026-11-30', 'FOOD_AND_DRINK', 'MEDICAL');
        """)
        self.seed_transaction("shared", override="TRAVEL")
        self.execute(self.apply_sql([], [], [{"transaction_id": "shared"}]))
        self.assertEqual(self.execute(f"""
            SELECT item_id::text || ':' || plaid_removed::text || ':' || custom_category
            FROM public.transactions WHERE plaid_transaction_id = 'shared'
            ORDER BY item_id;
        """).stdout.splitlines(), sorted([
            f"{self.item}:true:TRAVEL", f"{other_item}:false:MEDICAL"
        ]))
        self.assertEqual(self.execute(f"""
            SELECT sync_cursor FROM public.plaid_items WHERE id = '{other_item}';
        """).stdout.strip(), "other-cursor")

    def test_category_update_policy_rejects_tombstones_and_other_users(self):
        other_user, other_item, other_account = (str(uuid4()) for _ in range(3))
        self.seed_transaction("active")
        self.seed_transaction("removed", override="MEDICAL")
        self.execute(f"""
            UPDATE public.transactions SET plaid_removed = true
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'removed';
            INSERT INTO auth.users (id) VALUES ('{other_user}');
            INSERT INTO public.plaid_items
                (id, user_id, plaid_item_id, environment, status, sync_cursor)
            VALUES ('{other_item}', '{other_user}', 'other-{other_item}',
                    'sandbox', 'active', 'other-cursor');
            INSERT INTO public.accounts
                (id, user_id, item_id, plaid_account_id, name, type)
            VALUES ('{other_account}', '{other_user}', '{other_item}',
                    'account', 'Other synthetic account', 'depository');
            INSERT INTO public.transactions
                (user_id, item_id, account_id, plaid_transaction_id, amount,
                 transaction_date, category, custom_category)
            VALUES ('{other_user}', '{other_item}', '{other_account}', 'other',
                    5, '2026-11-30', 'FOOD_AND_DRINK', 'MEDICAL');
            GRANT USAGE ON SCHEMA auth TO authenticated;
            CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql
            AS 'SELECT NULLIF(current_setting(''request.jwt.claim.sub'', true), '''')::uuid';
        """)
        try:
            result = self.execute(f"""
                SET ROLE authenticated;
                SET "request.jwt.claim.sub" = '{self.user}';
                UPDATE public.transactions SET custom_category = 'TRAVEL'
                WHERE plaid_transaction_id IN ('active', 'removed', 'other')
                RETURNING plaid_transaction_id;
            """)
            self.assertEqual(result.stdout.splitlines(), ["active"])
            rows = self.execute(f"""
                SELECT plaid_transaction_id || ':' || COALESCE(custom_category, '-')
                FROM public.transactions
                WHERE item_id IN ('{self.item}', '{other_item}')
                ORDER BY plaid_transaction_id;
            """).stdout.splitlines()
            self.assertEqual(rows, ["active:TRAVEL", "other:MEDICAL", "removed:MEDICAL"])
        finally:
            self.execute("""
                CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql
                AS 'SELECT NULL::uuid';
            """)

    def test_scope_and_cursor_conflicts_do_not_change_data(self):
        other_user = str(uuid4())
        self.execute(f"INSERT INTO auth.users (id) VALUES ('{other_user}');")
        for args in (
            {"user": other_user},
            {"environment": "production"},
            {"item": str(uuid4())},
            {"expected": "stale-cursor"},
        ):
            with self.subTest(args=args):
                result = self.execute(
                    self.apply_sql([transaction("not-written")], [], [], **args), check=False
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.cursor(), "cursor-start")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id = '{self.item}';"
        ).stdout.strip(), "0")

    def test_initial_cursor_and_empty_next_cursor_handling(self):
        empty = self.execute(
            self.apply_sql([transaction("not-written")], [], [], next_cursor=""), check=False
        )
        self.assertNotEqual(empty.returncode, 0)
        self.assertEqual(self.cursor(), "cursor-start")

        initial_item, initial_account = str(uuid4()), str(uuid4())
        self.execute(f"""
            INSERT INTO public.plaid_items
                (id, user_id, plaid_item_id, environment, status, sync_cursor)
            VALUES ('{initial_item}', '{self.user}', 'initial-{initial_item}',
                    'sandbox', 'active', NULL);
            INSERT INTO public.accounts
                (id, user_id, item_id, plaid_account_id, name, type)
            VALUES ('{initial_account}', '{self.user}', '{initial_item}',
                    'account', 'Initial synthetic account', 'depository');
        """)
        result = self.execute(self.apply_sql(
            [transaction("initial")], [], [], expected=None, item=initial_item
        ))
        self.assertEqual(result.stdout.strip(), "applied")
        self.assertEqual(self.execute(f"""
            SELECT sync_cursor FROM public.plaid_items WHERE id = '{initial_item}';
        """).stdout.strip(), "cursor-end")

    def test_pending_override_requires_same_account_and_unambiguous_identity(self):
        second_account = str(uuid4())
        self.execute(f"""
            INSERT INTO public.accounts
                (id, user_id, item_id, plaid_account_id, name, type)
            VALUES ('{second_account}', '{self.user}', '{self.item}',
                    'other-account', 'Other synthetic account', 'depository');
        """)
        self.seed_transaction("pending", override="TRAVEL", pending=True, account=second_account)
        added = [transaction("posted", pending_transaction_id="pending")]
        self.execute(self.apply_sql(added, [], [{"transaction_id": "pending"}]))
        self.assertEqual(self.execute(f"""
            SELECT COALESCE(custom_category, '-') FROM public.transactions
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'posted';
        """).stdout.strip(), "-")

        ambiguous = [
            transaction("posted-one", pending_transaction_id="another-pending"),
            transaction("posted-two", pending_transaction_id="another-pending"),
        ]
        failure = self.execute(
            self.apply_sql(ambiguous, [], [{"transaction_id": "another-pending"}],
                           expected="cursor-end", next_cursor="cursor-next"),
            check=False,
        )
        self.assertNotEqual(failure.returncode, 0)
        self.assertEqual(self.cursor(), "cursor-end")
        self.assertEqual(self.execute(f"""
            SELECT count(*) FROM public.transactions
            WHERE item_id = '{self.item}' AND plaid_transaction_id LIKE 'posted-%';
        """).stdout.strip(), "0")

    def test_existing_posted_category_reset_is_not_overwritten(self):
        self.seed_transaction("pending", override="TRAVEL", pending=True)
        self.seed_transaction("posted")
        self.execute(self.apply_sql(
            [transaction("posted", pending_transaction_id="pending")], [],
            [{"transaction_id": "pending"}],
        ))
        self.assertEqual(self.execute(f"""
            SELECT COALESCE(custom_category, '-') FROM public.transactions
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'posted';
        """).stdout.strip(), "-")

    def test_accumulated_history_survives_sync_and_removed_is_tombstoned(self):
        self.seed_transaction("historic", override="TRAVEL")
        self.seed_transaction("pending", override="MEDICAL", pending=True)
        self.execute(f"""
            UPDATE public.transactions SET transaction_date = '2020-01-01'
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'historic';
        """)
        self.execute(self.apply_sql(
            [transaction("posted", pending_transaction_id="pending")], [],
            [{"transaction_id": "pending"}],
        ))
        self.execute(self.apply_sql(
            [transaction("new")], [], [], expected="cursor-end", next_cursor="cursor-next"
        ))
        rows = self.execute(f"""
            SELECT plaid_transaction_id || ':' || transaction_date::text || ':'
                   || COALESCE(custom_category, '-') || ':' || plaid_removed::text
            FROM public.transactions WHERE item_id = '{self.item}'
            ORDER BY plaid_transaction_id;
        """).stdout.splitlines()
        self.assertEqual(rows, [
            "historic:2020-01-01:TRAVEL:false",
            "new:2026-12-01:-:false",
            "pending:2026-11-30:MEDICAL:true",
            "posted:2026-12-01:MEDICAL:false",
        ])

    def test_concurrent_override_edit_is_revalidated_at_commit(self):
        self.seed_transaction("pending", override="TRAVEL", pending=True)
        self.seed_transaction("posted")
        edit_sql = f"""
            BEGIN;
            UPDATE public.transactions SET custom_category = 'MEDICAL'
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'posted';
            SELECT pg_advisory_xact_lock(821573042);
            SELECT pg_sleep(3);
            COMMIT;
        """
        editor = subprocess.Popen(
            self.command() + ["-c", edit_sql], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if editor.poll() is not None:
                    self.fail("Category edit ended before acquiring the test lock.")
                probe = self.execute("SELECT pg_try_advisory_lock(821573042);").stdout.strip()
                if probe == "f":
                    break
                time.sleep(0.05)
            else:
                self.fail("Category edit did not acquire the test lock.")

            self.execute(self.apply_sql(
                [transaction("posted", pending_transaction_id="pending")], [],
                [{"transaction_id": "pending"}],
            ))
            _, stderr = editor.communicate(timeout=10)
            self.assertEqual(editor.returncode, 0, stderr)
            self.assertEqual(self.execute(f"""
                SELECT custom_category FROM public.transactions
                WHERE item_id = '{self.item}' AND plaid_transaction_id = 'posted';
            """).stdout.strip(), "MEDICAL")
        finally:
            if editor.poll() is None:
                editor.terminate()
                editor.communicate(timeout=10)

    def test_concurrent_stale_batch_cannot_advance_cursor(self):
        first_sql = (
            "BEGIN; " + self.apply_sql([transaction("first")], [], [], next_cursor="first-cursor")
            + " SELECT pg_advisory_xact_lock(821573041); SELECT pg_sleep(5); COMMIT;"
        )
        first = subprocess.Popen(
            self.command() + ["-c", first_sql], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        second = None
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if first.poll() is not None:
                    self.fail("First sync ended before acquiring the test lock.")
                probe = self.execute("SELECT pg_try_advisory_lock(821573041);").stdout.strip()
                if probe == "f":
                    break
                time.sleep(0.05)
            else:
                self.fail("First sync did not acquire the test lock.")

            second = subprocess.Popen(
                self.command() + [
                    "-c", self.apply_sql(
                        [transaction("second")], [], [], next_cursor="second-cursor"
                    ),
                ],
                env={**self.env, "PGAPPNAME": "olli_sync_race_second"},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            while time.monotonic() < deadline:
                waiting = self.execute("""
                    SELECT count(*) FROM pg_catalog.pg_stat_activity
                    WHERE application_name = 'olli_sync_race_second'
                      AND wait_event_type = 'Lock';
                """).stdout.strip()
                if waiting == "1":
                    break
                if first.poll() is not None or second.poll() is not None:
                    self.fail("Concurrent sync did not wait for the Item lock.")
                time.sleep(0.05)
            else:
                self.fail("Concurrent sync did not reach the Item lock.")
            first_out, first_err = first.communicate(timeout=10)
            _, second_err = second.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, first_err)
            self.assertIn("applied", first_out)
            self.assertNotEqual(second.returncode, 0)
            self.assertIn("cursor conflict", second_err)
            self.assertEqual(self.cursor(), "first-cursor")
            self.assertEqual(self.execute(f"""
                SELECT plaid_transaction_id FROM public.transactions
                WHERE item_id = '{self.item}' ORDER BY plaid_transaction_id;
            """).stdout.splitlines(), ["first"])
        finally:
            if first.poll() is None:
                first.terminate()
                first.communicate(timeout=10)
            if second is not None and second.poll() is None:
                second.terminate()
                second.communicate(timeout=10)

    def test_concurrent_identical_receipt_is_applied_once(self):
        batch_id = str(uuid4())
        batch_sql = self.apply_sql([transaction("one")], [], [], batch_id=batch_id)
        first = subprocess.Popen(
            self.command() + ["-c", (
                "BEGIN; " + batch_sql
                + " SELECT pg_advisory_xact_lock(821573043); SELECT pg_sleep(3); COMMIT;"
            )],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if first.poll() is not None:
                    self.fail("First sync ended before acquiring the test lock.")
                if self.execute(
                    "SELECT pg_try_advisory_lock(821573043);"
                ).stdout.strip() == "f":
                    break
                time.sleep(0.05)
            else:
                self.fail("First sync did not acquire the test lock.")
            self.assertEqual(self.execute(batch_sql).stdout.strip(), "applied")
            _, stderr = first.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, stderr)
            self.assertEqual(self.cursor(), "cursor-end")
            self.assertEqual(self.execute(f"""
                SELECT count(*) FROM public.transactions WHERE item_id = '{self.item}';
            """).stdout.strip(), "1")
            self.assertEqual(self.execute(f"""
                SELECT count(*) FROM public.plaid_sync_batch_receipts
                WHERE batch_id = '{batch_id}';
            """).stdout.strip(), "1")
        finally:
            if first.poll() is None:
                first.terminate()
                first.communicate(timeout=10)

    def test_batch_function_is_service_role_only(self):
        signature = "public.apply_plaid_sync_batch(uuid,uuid,uuid,text,text,text,jsonb,jsonb,jsonb)"
        result = self.execute(f"""
            SELECT has_function_privilege('anon', '{signature}', 'EXECUTE'),
                   has_function_privilege('authenticated', '{signature}', 'EXECUTE'),
                   has_function_privilege('service_role', '{signature}', 'EXECUTE');
        """)
        self.assertEqual(result.stdout.strip(), "f|f|t")
        applied = self.execute(
            "SET ROLE service_role; " + self.apply_sql([transaction("service")], [], [])
        )
        self.assertEqual(applied.stdout.strip(), "applied")

    def test_unprivileged_roles_cannot_call_sync_or_read_receipts(self):
        for role in ("anon", "authenticated"):
            with self.subTest(role=role):
                result = self.execute(
                    f"SET ROLE {role}; " + self.apply_sql([transaction("denied")], [], []),
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("permission denied", result.stderr.lower())
                result = self.execute(
                    f"SET ROLE {role}; SELECT count(*) FROM public.plaid_sync_batch_receipts;",
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("permission denied", result.stderr.lower())
        self.assertEqual(self.cursor(), "cursor-start")


if __name__ == "__main__":
    unittest.main()
