import asyncio
import base64
import hashlib
import hmac
import importlib
import json
import os
import secrets
import socket
import subprocess
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from postgrest import SyncPostgrestClient

import test_supabase_sync_postgres as pgtest


def jwt(secret, role, user_id=None):
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    claims = {"role": role, "exp": int(time.time()) + 600}
    if user_id:
        claims["sub"] = user_id
    payload = encode(json.dumps(claims).encode())
    message = header + b"." + payload
    signature = encode(hmac.new(secret.encode(), message, hashlib.sha256).digest())
    return (message + b"." + signature).decode()


class PostgRESTFixture:
    command = pgtest.SupabaseSyncPostgresTests.__dict__["command"]
    execute = pgtest.SupabaseSyncPostgresTests.__dict__["execute"]
    execute_file = pgtest.SupabaseSyncPostgresTests.__dict__["execute_file"]
    stop_cluster = pgtest.SupabaseSyncPostgresTests.__dict__["stop_cluster"]
    seed_transaction = pgtest.SupabaseSyncPostgresTests.seed_transaction
    cursor = pgtest.SupabaseSyncPostgresTests.cursor
    revision_migration = False
    recovery_migration = False

    @classmethod
    def setUpClass(cls):
        postgrest = os.environ.get("TEST_POSTGREST_BIN")
        if not postgrest or not Path(postgrest).is_file():
            raise unittest.SkipTest("TEST_POSTGREST_BIN must point to a local PostgREST executable.")
        pgtest.SupabaseSyncPostgresTests.setUpClass.__func__(cls)
        if cls.revision_migration:
            cls.execute_file(pgtest.MIGRATIONS / "20261217210000_revision_checked_sync.sql")
        if cls.recovery_migration:
            cls.execute_file(pgtest.MIGRATIONS / "20261217220000_supabase_sync_recovery.sql")
        authenticator_password = secrets.token_hex(24)
        cls.jwt_secret = secrets.token_urlsafe(48)
        cls.execute("""
            CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql
            AS $$ SELECT (NULLIF(current_setting('request.jwt.claims', true), '')::jsonb->>'sub')::uuid $$;
            GRANT USAGE ON SCHEMA auth TO anon, authenticated, service_role;
        """)
        cls.execute(f"""
            CREATE ROLE postgrest_test LOGIN PASSWORD '{authenticator_password}';
            GRANT anon, authenticated, service_role TO postgrest_test;
            GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
        """)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.http_port = sock.getsockname()[1]
        cls.base_url = f"http://127.0.0.1:{cls.http_port}"
        env = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith(("PG", "PGRST", "SUPABASE", "PLAID"))
        }
        env.update({
            "PATH": str(cls.bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "PGRST_DB_URI": (
                f"postgresql://postgrest_test:{authenticator_password}"
                f"@127.0.0.1:{cls.port}/postgres"
            ),
            "PGRST_DB_SCHEMAS": "public",
            "PGRST_DB_ANON_ROLE": "anon",
            "PGRST_JWT_SECRET": cls.jwt_secret,
            "PGRST_SERVER_HOST": "127.0.0.1",
            "PGRST_SERVER_PORT": str(cls.http_port),
        })
        cls.server_log = open(Path(cls.temp.name) / "postgrest.log", "w", encoding="utf-8")
        cls.addClassCleanup(cls.server_log.close)
        cls.server = subprocess.Popen(
            [postgrest], env=env, stdout=cls.server_log, stderr=subprocess.STDOUT
        )
        cls.addClassCleanup(cls.stop_postgrest)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if cls.server.poll() is not None:
                raise RuntimeError("The isolated PostgREST server exited during startup.")
            try:
                response = httpx.get(cls.base_url + "/", trust_env=False, timeout=1)
                if response.status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        raise RuntimeError("The isolated PostgREST server did not become ready.")

    @classmethod
    def stop_postgrest(cls):
        if cls.server.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     f"Stop-Process -Id {cls.server.pid} -ErrorAction Stop"],
                    check=True, capture_output=True, timeout=10,
                )
            else:
                cls.server.terminate()
            cls.server.wait(timeout=10)

    def setUp(self):
        pgtest.SupabaseSyncPostgresTests.setUp(self)
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex
        allowed = ("127.0.0.1", self.http_port)

        def guarded_connect(sock, address):
            if address != allowed:
                raise AssertionError("Only the disposable PostgREST server is reachable.")
            return original_connect(sock, address)

        def guarded_connect_ex(sock, address):
            if address != allowed:
                raise AssertionError("Only the disposable PostgREST server is reachable.")
            return original_connect_ex(sock, address)

        patcher = patch("socket.socket.connect", guarded_connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher_ex = patch("socket.socket.connect_ex", guarded_connect_ex)
        patcher_ex.start()
        self.addCleanup(patcher_ex.stop)

    def request(self, method, path, *, role="authenticated", user=None, body=None):
        token = jwt(self.jwt_secret, role, user or self.user) if role else None
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.request(
            method, self.base_url + path, headers=headers, json=body,
            trust_env=False, timeout=10,
        )

    def category_body(self, **changes):
        return {
            "p_operation_id": str(uuid4()), "p_item_id": self.item,
            "p_environment": "sandbox", "p_transaction_id": "target",
            "p_expected_revision": 0, "p_category": "TRAVEL", **changes,
        }

    def batch_body(self, **changes):
        return {
            "p_batch_id": str(uuid4()), "p_user_id": self.user, "p_item_id": self.item,
            "p_environment": "sandbox", "p_expected_cursor": "cursor-start",
            "p_next_cursor": "cursor-next", "p_added": [pgtest.transaction("new")],
            "p_modified": [], "p_removed": [], **changes,
        }

    def call_legacy_endpoints(self):
        database = importlib.import_module("app.database")
        with patch.object(database, "DB_NAME", str(Path(self.temp.name) / "import.db")):
            main = importlib.import_module("app.main")
        supabase = importlib.import_module("app.supabase_client")
        auth = importlib.import_module("app.auth")
        token = jwt(self.jwt_secret, "authenticated", self.user)
        headers = {"Authorization": f"Bearer {token}"}
        http_client = httpx.Client(base_url=self.base_url, headers=headers, trust_env=False)
        real_client = SyncPostgrestClient(self.base_url, headers=headers, http_client=http_client)

        async def exercise():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test.local"
            ) as client:
                updated = await client.patch(
                    "/transactions/target/category",
                    params={"item_id": self.item}, json={"category": "TRAVEL"},
                )
                reset = await client.delete(
                    "/transactions/target/category", params={"item_id": self.item}
                )
            return updated.status_code, reset.status_code

        original_override = main.app.dependency_overrides.get(main.get_dashboard_user)
        main.app.dependency_overrides[main.get_dashboard_user] = lambda: auth.AuthenticatedUser(
            self.user, token
        )
        try:
            with patch.object(main, "DASHBOARD_DATA_SOURCE", "supabase"), \
                 patch.object(main, "PLAID_SYNC_REVISIONS_ENABLED", False), \
                 patch.object(supabase, "PLAID_SYNC_REVISIONS_ENABLED", False), \
                 patch.object(supabase, "PLAID_SYNC_TOMBSTONES_ENABLED", False), \
                 patch.object(supabase, "get_supabase_user_client", return_value=real_client):
                return self.loop.run_until_complete(exercise())
        finally:
            if original_override is None:
                main.app.dependency_overrides.pop(main.get_dashboard_user, None)
            else:
                main.app.dependency_overrides[main.get_dashboard_user] = original_override
            real_client.aclose()


class LegacyPostgRESTTests(PostgRESTFixture, unittest.TestCase):
    def test_existing_category_endpoints_work_before_revision_migration(self):
        self.seed_transaction("target")
        self.assertEqual(self.call_legacy_endpoints(), (200, 200))


class RevisionPostgRESTTests(PostgRESTFixture, unittest.TestCase):
    revision_migration = True
    recovery_migration = True

    def test_existing_rpc_wrappers_use_real_postgrest(self):
        supabase = importlib.import_module("app.supabase_client")
        self.seed_transaction("target")
        user_token = jwt(self.jwt_secret, "authenticated", self.user)
        service_token = jwt(self.jwt_secret, "service_role")
        user_headers = {"Authorization": f"Bearer {user_token}"}
        service_headers = {"Authorization": f"Bearer {service_token}"}
        with httpx.Client(base_url=self.base_url, headers=user_headers, trust_env=False) as user_http, \
             httpx.Client(base_url=self.base_url, headers=service_headers, trust_env=False) as service_http:
            user_client = SyncPostgrestClient(self.base_url, headers=user_headers, http_client=user_http)
            service_client = SyncPostgrestClient(
                self.base_url, headers=service_headers, http_client=service_http
            )
            with patch.object(supabase, "get_supabase_user_client", return_value=user_client), \
                 patch.object(supabase, "get_supabase_client", return_value=service_client):
                category_revision = supabase.compare_and_set_supabase_category(
                    user_token, str(uuid4()), self.item, "sandbox", "target", 0, "TRAVEL"
                )
                self.assertEqual(category_revision, 1)
                revision = supabase.get_transaction_scope_revision(self.user, "sandbox")
                snapshot = supabase.get_sqlite_replica_snapshot(self.user, "sandbox")
                self.assertEqual(snapshot["revision"], revision)
                self.assertEqual(snapshot["transactions"][0]["custom_category"], "TRAVEL")
                body = self.batch_body()
                supabase.apply_supabase_transaction_batch(
                    body["p_batch_id"], self.user, self.item, "sandbox",
                    body["p_expected_cursor"], {
                        "next_cursor": body["p_next_cursor"], "added": body["p_added"],
                        "modified": [], "removed": [],
                    },
                )
                self.assertEqual(self.cursor(), "cursor-next")

    def test_revision_category_endpoints_use_user_supplied_versions_and_receipts(self):
        self.seed_transaction("target")
        database = importlib.import_module("app.database")
        with patch.object(database, "DB_NAME", str(Path(self.temp.name) / "import.db")):
            main = importlib.import_module("app.main")
        supabase = importlib.import_module("app.supabase_client")
        dashboard = importlib.import_module("app.dashboard_repository")
        auth = importlib.import_module("app.auth")
        token = jwt(self.jwt_secret, "authenticated", self.user)
        headers = {"Authorization": f"Bearer {token}"}
        with httpx.Client(base_url=self.base_url, headers=headers, trust_env=False) as http_client:
            real_client = SyncPostgrestClient(self.base_url, headers=headers, http_client=http_client)
            operation = str(uuid4())

            async def exercise():
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test.local"
                ) as client:
                    path = "/transactions/target/category"
                    recent = await client.get("/recent-transactions")
                    params = {"item_id": self.item, "expected_revision": 0, "operation_id": operation}
                    first = await client.patch(path, params=params, json={"category": "TRAVEL"})
                    retry = await client.patch(path, params=params, json={"category": "TRAVEL"})
                    conflict = await client.patch(
                        path, params={**params, "operation_id": str(uuid4())},
                        json={"category": "MEDICAL"},
                    )
                    reset = await client.delete(
                        path, params={"item_id": self.item, "expected_revision": 1,
                                      "operation_id": str(uuid4())},
                    )
                    missing = await client.delete(path, params={"item_id": self.item})
                    return recent, first, retry, conflict, reset, missing

            original = main.app.dependency_overrides.get(main.get_dashboard_user)
            main.app.dependency_overrides[main.get_dashboard_user] = lambda: auth.AuthenticatedUser(
                self.user, token
            )
            try:
                with patch.object(main, "DASHBOARD_DATA_SOURCE", "supabase"), \
                     patch.object(main, "DASHBOARD_PLAID_ENV", "sandbox"), \
                     patch.object(main, "PLAID_SYNC_REVISIONS_ENABLED", True), \
                     patch.object(main, "PLAID_SYNC_TOMBSTONES_ENABLED", True), \
                     patch.object(dashboard, "DASHBOARD_DATA_SOURCE", "supabase"), \
                     patch.object(dashboard, "PLAID_SYNC_REVISIONS_ENABLED", True), \
                     patch.object(dashboard, "PLAID_SYNC_TOMBSTONES_ENABLED", True), \
                     patch.object(supabase, "PLAID_SYNC_REVISIONS_ENABLED", True), \
                     patch.object(supabase, "PLAID_SYNC_TOMBSTONES_ENABLED", True), \
                     patch.object(supabase, "get_supabase_user_client", return_value=real_client):
                    recent, first, retry, conflict, reset, missing = self.loop.run_until_complete(exercise())
            finally:
                if original is None:
                    main.app.dependency_overrides.pop(main.get_dashboard_user, None)
                else:
                    main.app.dependency_overrides[main.get_dashboard_user] = original
            self.assertEqual(recent.status_code, 200, recent.text)
            self.assertEqual(recent.json()[0]["category_revision"], 0)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()["category_revision"], 1)
            self.assertEqual(retry.json(), first.json())
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertEqual(reset.status_code, 200, reset.text)
            self.assertEqual(reset.json()["category_revision"], 2)
            self.assertEqual(missing.status_code, 422)

    def test_owner_sqlite_category_replication_failure_recovers_and_other_user_is_denied(self):
        self.seed_transaction("target")
        database = importlib.import_module("app.database")
        with patch.object(database, "DB_NAME", str(Path(self.temp.name) / "import.db")):
            main = importlib.import_module("app.main")
        replication = importlib.import_module("app.sqlite_replication")
        supabase = importlib.import_module("app.supabase_client")
        auth = importlib.import_module("app.auth")
        other_id = str(uuid4())
        self.execute(f"INSERT INTO auth.users (id) VALUES ('{other_id}');")
        token = jwt(self.jwt_secret, "authenticated", self.user)
        owner = auth.AuthenticatedUser(self.user, token)
        other = auth.AuthenticatedUser(other_id, jwt(self.jwt_secret, "authenticated", other_id))
        current = [owner]
        user_headers = {"Authorization": f"Bearer {token}"}
        service_headers = {"Authorization": f"Bearer {jwt(self.jwt_secret, 'service_role')}"}
        with ExitStack() as stack:
            user_http = stack.enter_context(httpx.Client(
                base_url=self.base_url, headers=user_headers, trust_env=False
            ))
            service_http = stack.enter_context(httpx.Client(
                base_url=self.base_url, headers=service_headers, trust_env=False
            ))
            user_client = SyncPostgrestClient(self.base_url, headers=user_headers, http_client=user_http)
            service_client = SyncPostgrestClient(
                self.base_url, headers=service_headers, http_client=service_http
            )
            for target, name, value in (
                (database, "DB_NAME", str(Path(self.temp.name) / "owner-replica.db")),
                (database, "SUPABASE_USER_ID", self.user),
                (database, "PLAID_SYNC_REVISIONS_ENABLED", True),
                (database, "PLAID_SYNC_TOMBSTONES_ENABLED", True),
                (main, "DASHBOARD_DATA_SOURCE", "sqlite"),
                (main, "DASHBOARD_PLAID_ENV", "sandbox"),
                (main, "PLAID_SYNC_REVISIONS_ENABLED", True),
                (main, "PLAID_SYNC_TOMBSTONES_ENABLED", True),
                (auth, "DASHBOARD_DATA_SOURCE", "sqlite"),
            ):
                stack.enter_context(patch.object(target, name, value))
            stack.enter_context(patch.object(auth, "get_supabase_user_id", return_value=self.user))
            stack.enter_context(patch.object(replication, "get_supabase_user_id", return_value=self.user))
            stack.enter_context(patch.object(supabase, "get_supabase_client", return_value=service_client))
            stack.enter_context(patch.object(supabase, "get_supabase_user_client", return_value=user_client))
            database.create_tables()
            replication.initialize_sqlite_replication()
            replication.reconcile_sqlite(owner, "sandbox")
            operation = str(uuid4())
            params = {"item_id": self.item, "expected_revision": 0, "operation_id": operation}

            async def exercise():
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test.local"
                ) as client:
                    with patch.object(main, "reconcile_sqlite", side_effect=replication.ReplicationError("offline")):
                        failed = await client.patch(
                            "/transactions/target/category", params=params, json={"category": "TRAVEL"}
                        )
                    with self.assertRaises(database.ReplicaStaleError):
                        database.get_dashboard_transactions()
                    current[0] = other
                    denied = await client.patch(
                        "/transactions/target/category", params=params, json={"category": "MEDICAL"}
                    )
                    current[0] = owner
                    retried = await client.patch(
                        "/transactions/target/category", params=params, json={"category": "TRAVEL"}
                    )
                    return failed, denied, retried

            original = main.app.dependency_overrides.get(main.get_current_user)
            main.app.dependency_overrides[main.get_current_user] = lambda: current[0]
            try:
                failed, denied, retried = self.loop.run_until_complete(exercise())
            finally:
                if original is None:
                    main.app.dependency_overrides.pop(main.get_current_user, None)
                else:
                    main.app.dependency_overrides[main.get_current_user] = original
            self.assertEqual(failed.status_code, 503, failed.text)
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual(database.get_dashboard_transactions(), [(5.0, "FOOD_AND_DRINK", "TRAVEL")])

    def test_supabase_recovery_is_scoped_idempotent_and_does_not_touch_sqlite(self):
        recovery = importlib.import_module("app.supabase_sync_recovery")
        database = importlib.import_module("app.database")
        auth = importlib.import_module("app.auth")
        owner = auth.AuthenticatedUser(self.user, jwt(self.jwt_secret, "authenticated", self.user))
        other_id = str(uuid4())
        self.execute(f"INSERT INTO auth.users (id) VALUES ('{other_id}');")
        other = auth.AuthenticatedUser(other_id, jwt(self.jwt_secret, "authenticated", other_id))
        batch_id = str(uuid4())
        batch = {
            "next_cursor": "cursor-next", "added": [pgtest.transaction("new")],
            "modified": [], "removed": [],
        }
        service_token = jwt(self.jwt_secret, "service_role")
        headers = {"Authorization": f"Bearer {service_token}"}
        with httpx.Client(base_url=self.base_url, headers=headers, trust_env=False) as http_client:
            client = SyncPostgrestClient(self.base_url, headers=headers, http_client=http_client)
            with patch.object(recovery, "get_supabase_client", return_value=client), \
                 patch.object(database, "get_connection", side_effect=AssertionError("SQLite is forbidden")):
                self.assertEqual(
                    recovery.prepare_supabase_recovery(
                        owner, self.item, "sandbox", batch_id, "cursor-start", batch
                    ), "prepared"
                )
                self.assertEqual(
                    recovery.prepare_supabase_recovery(
                        owner, self.item, "sandbox", batch_id, "cursor-start", batch
                    ), "prepared"
                )
                self.assertEqual(recovery.find_pending_supabase_recovery(owner, self.item, "sandbox"), batch_id)
                self.assertIsNone(recovery.find_pending_supabase_recovery(other, self.item, "sandbox"))
                with self.assertRaises(recovery.SupabaseWriteError):
                    recovery.apply_supabase_recovery(other, self.item, "sandbox", batch_id)
                with self.assertRaises(recovery.SupabaseWriteError):
                    recovery.apply_supabase_recovery(owner, self.item, "production", batch_id)
                recovery.apply_supabase_recovery(owner, self.item, "sandbox", batch_id)
                recovery.apply_supabase_recovery(owner, self.item, "sandbox", batch_id)
                self.assertIsNone(recovery.find_pending_supabase_recovery(owner, self.item, "sandbox"))
        self.assertEqual(self.cursor(), "cursor-next")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id='{self.item}';"
        ).stdout.strip(), "1")
        denied = self.request(
            "POST", "/rpc/apply_plaid_sync_recovery",
            body={"p_batch_id": batch_id, "p_user_id": self.user,
                  "p_item_id": self.item, "p_environment": "sandbox"},
        )
        self.assertGreaterEqual(denied.status_code, 400, denied.text)

    def test_two_users_recover_independent_items_and_environments(self):
        recovery = importlib.import_module("app.supabase_sync_recovery")
        database = importlib.import_module("app.database")
        auth = importlib.import_module("app.auth")
        other_id, other_item, other_account = (str(uuid4()) for _ in range(3))
        self.execute(f"""
            INSERT INTO auth.users (id) VALUES ('{other_id}');
            INSERT INTO public.plaid_items (id, user_id, plaid_item_id, environment, status, sync_cursor)
            VALUES ('{other_item}', '{other_id}', 'item-{other_item}', 'production', 'active', 'other-start');
            INSERT INTO public.accounts (id, user_id, item_id, plaid_account_id, environment, name, type)
            VALUES ('{other_account}', '{other_id}', '{other_item}', 'account', 'production', 'Synthetic', 'credit');
        """)
        owner = auth.AuthenticatedUser(self.user, jwt(self.jwt_secret, "authenticated", self.user))
        other = auth.AuthenticatedUser(other_id, jwt(self.jwt_secret, "authenticated", other_id))
        first_id, second_id = str(uuid4()), str(uuid4())
        first = {"added": [pgtest.transaction("first")], "modified": [], "removed": [],
                 "next_cursor": "first-next"}
        second = {"added": [pgtest.transaction("second")], "modified": [], "removed": [],
                  "next_cursor": "other-next"}
        headers = {"Authorization": f"Bearer {jwt(self.jwt_secret, 'service_role')}"}
        with httpx.Client(base_url=self.base_url, headers=headers, trust_env=False) as http_client:
            client = SyncPostgrestClient(self.base_url, headers=headers, http_client=http_client)
            with patch.object(recovery, "get_supabase_client", return_value=client), \
                 patch.object(database, "get_connection", side_effect=AssertionError("SQLite is forbidden")):
                recovery.prepare_supabase_recovery(owner, self.item, "sandbox", first_id, "cursor-start", first)
                recovery.prepare_supabase_recovery(other, other_item, "production", second_id, "other-start", second)
                self.assertEqual(recovery.find_pending_supabase_recovery(owner, self.item, "sandbox"), first_id)
                self.assertEqual(recovery.find_pending_supabase_recovery(other, other_item, "production"), second_id)
                with self.assertRaises(recovery.SupabaseWriteError):
                    recovery.apply_supabase_recovery(owner, other_item, "production", second_id)
                recovery.apply_supabase_recovery(other, other_item, "production", second_id)
                self.assertEqual(self.cursor(), "cursor-start")
                recovery.apply_supabase_recovery(owner, self.item, "sandbox", first_id)
        self.assertEqual(self.cursor(), "first-next")
        self.assertEqual(self.execute(
            f"SELECT sync_cursor FROM public.plaid_items WHERE id='{other_item}';"
        ).stdout.strip(), "other-next")
        self.assertEqual(self.execute(f"""
            SELECT count(*) FROM public.transactions
            WHERE (user_id = '{self.user}' AND item_id = '{self.item}' AND plaid_transaction_id = 'first')
               OR (user_id = '{other_id}' AND item_id = '{other_item}' AND plaid_transaction_id = 'second');
        """).stdout.strip(), "2")

    def test_failed_supabase_recovery_rolls_back_and_remains_prepared(self):
        body = self.batch_body(p_added=[
            pgtest.transaction("would-insert"), pgtest.transaction("bad", account="missing")
        ])
        prepared = self.request(
            "POST", "/rpc/prepare_plaid_sync_recovery", role="service_role", body=body
        )
        self.assertEqual(prepared.status_code, 200, prepared.text)
        response = self.request(
            "POST", "/rpc/apply_plaid_sync_recovery", role="service_role",
            body={"p_batch_id": body["p_batch_id"], "p_user_id": self.user,
                  "p_item_id": self.item, "p_environment": "sandbox"},
        )
        self.assertGreaterEqual(response.status_code, 400, response.text)
        self.assertEqual(self.cursor(), "cursor-start")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id='{self.item}';"
        ).stdout.strip(), "0")
        self.assertEqual(self.execute(
            f"SELECT state FROM public.plaid_sync_pending_batches WHERE batch_id='{body['p_batch_id']}';"
        ).stdout.strip(), "prepared")

    def test_recovery_preserves_old_history_and_pending_category_override(self):
        self.seed_transaction("historic", override="MEDICAL")
        self.seed_transaction("pending", override="TRAVEL", pending=True)
        self.execute(f"""
            UPDATE public.transactions SET transaction_date = '2026-09-20'
            WHERE item_id = '{self.item}' AND plaid_transaction_id = 'historic';
        """)
        first = self.batch_body(
            p_added=[pgtest.transaction("posted", pending_transaction_id="pending")],
            p_modified=[pgtest.transaction("historic", amount=22, date="2026-09-20")],
            p_removed=[{"transaction_id": "pending"}],
        )
        for body in (
            first,
            self.batch_body(
                p_expected_cursor="cursor-next", p_next_cursor="cursor-later",
                p_added=[pgtest.transaction("later")],
            ),
        ):
            prepared = self.request(
                "POST", "/rpc/prepare_plaid_sync_recovery", role="service_role", body=body
            )
            self.assertEqual(prepared.status_code, 200, prepared.text)
            applied = self.request(
                "POST", "/rpc/apply_plaid_sync_recovery", role="service_role",
                body={"p_batch_id": body["p_batch_id"], "p_user_id": self.user,
                      "p_item_id": self.item, "p_environment": "sandbox"},
            )
            self.assertEqual(applied.status_code, 200, applied.text)
        rows = self.execute(f"""
            SELECT plaid_transaction_id || ':' || COALESCE(custom_category, '-')
                   || ':' || plaid_removed::text
            FROM public.transactions WHERE item_id = '{self.item}' ORDER BY plaid_transaction_id;
        """).stdout.splitlines()
        self.assertEqual(rows, [
            "historic:MEDICAL:false", "later:-:false", "pending:TRAVEL:true", "posted:TRAVEL:false",
        ])

    def test_category_cas_receipt_and_stale_revision(self):
        self.seed_transaction("target")
        body = self.category_body()
        first = self.request("POST", "/rpc/compare_and_set_transaction_category", body=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), {"category_revision": 1})
        retry = self.request("POST", "/rpc/compare_and_set_transaction_category", body=body)
        self.assertEqual(retry.json(), first.json())
        stale = self.request(
            "POST", "/rpc/compare_and_set_transaction_category",
            body=self.category_body(p_category="MEDICAL"),
        )
        self.assertNotEqual(stale.status_code, 200)
        self.assertIn("revision conflict", stale.text)
        self.assertEqual(self.execute(
            f"SELECT custom_category FROM public.transactions WHERE item_id='{self.item}';"
        ).stdout.strip(), "TRAVEL")
        changed_retry = self.request(
            "POST", "/rpc/compare_and_set_transaction_category",
            body={**body, "p_category": "MEDICAL"},
        )
        self.assertGreaterEqual(changed_retry.status_code, 400)
        reset = self.request(
            "POST", "/rpc/compare_and_set_transaction_category",
            body=self.category_body(p_expected_revision=1, p_category=None),
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(reset.json(), {"category_revision": 2})

    def test_competing_http_category_edits_have_one_winner(self):
        self.seed_transaction("target")
        bodies = [self.category_body(p_category=value) for value in ("TRAVEL", "MEDICAL")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda body: self.request(
                    "POST", "/rpc/compare_and_set_transaction_category", body=body
                ),
                bodies,
            ))
        self.assertEqual(sum(result.status_code == 200 for result in results), 1)
        self.assertIn("revision conflict", next(r.text for r in results if r.status_code != 200))

    def test_multiple_users_items_and_environments_are_isolated(self):
        self.seed_transaction("target", override="MEDICAL")
        other_user, production_item, production_account, other_item, other_account = (
            str(uuid4()) for _ in range(5)
        )
        self.execute(f"""
            INSERT INTO auth.users (id) VALUES ('{other_user}');
            INSERT INTO public.plaid_items (id, user_id, plaid_item_id, environment, status)
            VALUES ('{production_item}', '{self.user}', 'item-{production_item}', 'production', 'active'),
                   ('{other_item}', '{other_user}', 'item-{other_item}', 'sandbox', 'active');
            INSERT INTO public.accounts (id, user_id, item_id, plaid_account_id, environment, name, type)
            VALUES ('{production_account}', '{self.user}', '{production_item}', 'account', 'production', 'Synthetic', 'credit'),
                   ('{other_account}', '{other_user}', '{other_item}', 'account', 'sandbox', 'Synthetic', 'credit');
            INSERT INTO public.transactions
                (user_id, item_id, account_id, plaid_transaction_id, amount, transaction_date, category, custom_category)
            VALUES ('{self.user}', '{production_item}', '{production_account}', 'target', 5, '2026-11-30', 'TRAVEL', NULL),
                   ('{other_user}', '{other_item}', '{other_account}', 'target', 5, '2026-11-30', 'TRAVEL', 'MEDICAL');
        """)
        for body in (
            self.category_body(p_item_id=production_item, p_environment="sandbox"),
            self.category_body(p_item_id=other_item, p_environment="sandbox"),
        ):
            response = self.request("POST", "/rpc/compare_and_set_transaction_category", body=body)
            self.assertGreaterEqual(response.status_code, 400, response.text)
        success = self.request(
            "POST", "/rpc/compare_and_set_transaction_category",
            body=self.category_body(p_item_id=production_item, p_environment="production"),
        )
        self.assertEqual(success.status_code, 200, success.text)
        values = self.execute(f"""
            SELECT item_id::text || ':' || COALESCE(custom_category, '-')
            FROM public.transactions WHERE item_id IN ('{self.item}', '{production_item}', '{other_item}');
        """).stdout.splitlines()
        self.assertEqual(set(values), {
            f"{self.item}:MEDICAL", f"{production_item}:TRAVEL", f"{other_item}:MEDICAL",
        })
        wrong_scope = self.request(
            "POST", "/rpc/apply_plaid_sync_batch", role="service_role",
            body=self.batch_body(p_item_id=other_item),
        )
        self.assertGreaterEqual(wrong_scope.status_code, 400, wrong_scope.text)

    def test_invalid_category_rolls_back_receipt_and_revision(self):
        self.seed_transaction("target")
        body = self.category_body(p_category="INVALID")
        before = self.execute(
            f"SELECT public.get_transaction_scope_revision('{self.user}', 'sandbox');"
        ).stdout
        response = self.request("POST", "/rpc/compare_and_set_transaction_category", body=body)
        self.assertGreaterEqual(response.status_code, 400, response.text)
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.category_edit_receipts WHERE operation_id='{body['p_operation_id']}';"
        ).stdout.strip(), "0")
        self.assertEqual(self.execute(
            f"SELECT public.get_transaction_scope_revision('{self.user}', 'sandbox');"
        ).stdout, before)

    def test_unauthorized_and_wrong_scope_category_requests(self):
        self.seed_transaction("target")
        other = str(uuid4())
        self.execute(f"INSERT INTO auth.users (id) VALUES ('{other}');")
        for role, user, body in (
            (None, None, self.category_body()),
            ("authenticated", other, self.category_body()),
            ("authenticated", self.user, self.category_body(p_environment="production")),
            ("authenticated", self.user, self.category_body(p_item_id=str(uuid4()))),
        ):
            response = self.request(
                "POST", "/rpc/compare_and_set_transaction_category",
                role=role, user=user, body=body,
            )
            self.assertGreaterEqual(response.status_code, 400, response.text)
        forged = jwt(secrets.token_urlsafe(48), "authenticated", self.user)
        response = httpx.post(
            self.base_url + "/rpc/compare_and_set_transaction_category",
            headers={"Authorization": f"Bearer {forged}"}, json=self.category_body(),
            trust_env=False, timeout=10,
        )
        self.assertEqual(response.status_code, 401, response.text)

    def test_sync_receipt_retry_cursor_conflict_and_scope(self):
        body = self.batch_body()
        self.assertEqual(
            self.request("POST", "/rpc/apply_plaid_sync_batch", role="service_role", body=body).json(),
            "applied",
        )
        retry = self.request("POST", "/rpc/apply_plaid_sync_batch", role="service_role", body=body)
        self.assertEqual(retry.json(), "applied")
        self.assertEqual(self.cursor(), "cursor-next")
        for change in (
            {"p_batch_id": str(uuid4())},
            {"p_batch_id": str(uuid4()), "p_environment": "production"},
            {"p_batch_id": str(uuid4()), "p_user_id": str(uuid4())},
        ):
            response = self.request(
                "POST", "/rpc/apply_plaid_sync_batch", role="service_role",
                body={**body, **change},
            )
            self.assertGreaterEqual(response.status_code, 400, response.text)
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id='{self.item}';"
        ).stdout.strip(), "1")

    def test_failed_batch_rolls_back_cursor_rows_revision_and_receipt(self):
        body = self.batch_body(p_added=[
            pgtest.transaction("would-insert"), pgtest.transaction("bad", account="missing")
        ])
        before = self.execute(
            f"SELECT public.get_transaction_scope_revision('{self.user}', 'sandbox');"
        ).stdout
        response = self.request("POST", "/rpc/apply_plaid_sync_batch", role="service_role", body=body)
        self.assertGreaterEqual(response.status_code, 400, response.text)
        self.assertEqual(self.cursor(), "cursor-start")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.transactions WHERE item_id='{self.item}';"
        ).stdout.strip(), "0")
        self.assertEqual(self.execute(
            f"SELECT count(*) FROM public.plaid_sync_batch_receipts WHERE batch_id='{body['p_batch_id']}';"
        ).stdout.strip(), "0")
        self.assertEqual(self.execute(
            f"SELECT public.get_transaction_scope_revision('{self.user}', 'sandbox');"
        ).stdout, before)

    def test_rpc_permissions_and_transaction_rls(self):
        self.seed_transaction("target")
        other = str(uuid4())
        self.execute(f"INSERT INTO auth.users (id) VALUES ('{other}');")
        body = self.batch_body()
        for role in (None, "authenticated"):
            response = self.request("POST", "/rpc/apply_plaid_sync_batch", role=role, body=body)
            self.assertGreaterEqual(response.status_code, 400, response.text)
        own = self.request("GET", "/transactions?select=plaid_transaction_id")
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(own.json(), [{"plaid_transaction_id": "target"}])
        self.assertEqual(
            self.request("GET", "/transactions?select=plaid_transaction_id", user=other).json(), []
        )
        revision = self.request(
            "POST", "/rpc/get_transaction_scope_revision",
            body={"p_user_id": self.user, "p_environment": "sandbox"},
        )
        self.assertGreaterEqual(revision.status_code, 400, revision.text)

    def test_legacy_endpoints_work_after_revision_migration_with_flag_disabled(self):
        self.seed_transaction("target")
        self.assertEqual(self.call_legacy_endpoints(), (200, 200))


if __name__ == "__main__":
    unittest.main()
