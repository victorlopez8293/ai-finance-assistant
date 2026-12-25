import asyncio
import importlib
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from plaid.exceptions import ApiException
from postgrest.exceptions import APIError


OWNER = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
ITEM_A = "00000000-0000-0000-0000-000000000011"
ITEM_B = "00000000-0000-0000-0000-000000000012"
ITEM_PROD = "00000000-0000-0000-0000-000000000013"
ITEM_OTHER = "00000000-0000-0000-0000-000000000014"


def transaction(transaction_id, *, amount=10, pending=False, date="2026-12-01", **extra):
    return {
        "transaction_id": transaction_id, "account_id": "account",
        "merchant_name": "Synthetic merchant", "amount": amount, "date": date,
        "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
        "pending": pending, **extra,
    }


def page(*, added=(), modified=(), removed=(), cursor, has_more=False):
    return {
        "added": list(added), "modified": list(modified),
        "removed": [{"transaction_id": ident} for ident in removed],
        "next_cursor": cursor, "has_more": has_more,
    }


def mutation_error():
    error = ApiException(status=400)
    error.body = json.dumps({"error_code": "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"})
    return error


class SyntheticSupabase:
    """A test double, not an implementation of PostgreSQL or PostgREST."""

    def __init__(self):
        self.items = {
            ITEM_A: {"user": OWNER, "environment": "sandbox", "cursor": None},
            ITEM_B: {"user": OWNER, "environment": "sandbox", "cursor": None},
            ITEM_PROD: {"user": OWNER, "environment": "production", "cursor": None},
            ITEM_OTHER: {"user": OTHER, "environment": "sandbox", "cursor": None},
        }
        self.rows = {}
        self.receipts = {}
        self.versions = {}
        self.calls = []
        self.lose_response = False
        self.fail_snapshot = False
        self.after_snapshot = None
        self.before_commit = None

    def version(self, user_id, environment):
        return self.versions.get((user_id, environment), 0)

    def bump(self, user_id, environment):
        key = (user_id, environment)
        self.versions[key] = self.version(*key) + 1

    def edit_category(self, item_id, ident, category):
        self.rows[(item_id, ident)]["custom_category"] = category
        item = self.items[item_id]
        self.bump(item["user"], item["environment"])

    def rpc(self, name, params):
        return SimpleNamespace(execute=lambda: self.execute(name, params))

    def execute(self, name, params):
        if name == "get_sqlite_replica_snapshot":
            if self.fail_snapshot:
                raise TimeoutError("synthetic snapshot unavailable")
            user_id, environment = params["p_user_id"], params["p_environment"]
            snapshot = {
                "user_id": user_id, "environment": environment,
                "transactions": [
                    deepcopy(row) for (item_id, _), row in self.rows.items()
                    if self.items[item_id]["user"] == user_id
                    and self.items[item_id]["environment"] == environment
                ],
            }
            if self.after_snapshot:
                callback, self.after_snapshot = self.after_snapshot, None
                callback()
            return SimpleNamespace(data=snapshot)
        if name != "apply_plaid_sync_batch":
            raise AssertionError("Unexpected synthetic RPC")
        self.calls.append(deepcopy(params))
        item_id, user_id = params["p_item_id"], params["p_user_id"]
        environment = params["p_environment"]
        item = self.items.get(item_id)
        if not item or (item["user"], item["environment"]) != (user_id, environment):
            raise APIError({"message": "scope conflict", "code": "P0001"})
        batch_id = params["p_batch_id"]
        if batch_id in self.receipts:
            if self.receipts[batch_id] != params:
                raise APIError({"message": "receipt conflict", "code": "P0001"})
            return SimpleNamespace(data="applied")
        if self.before_commit:
            callback, self.before_commit = self.before_commit, None
            callback()
        if item["cursor"] != params["p_expected_cursor"]:
            raise APIError({"message": "cursor conflict", "code": "40001"})

        updated = deepcopy(self.rows)
        inserted = set()
        for entry in params["p_added"] + params["p_modified"]:
            key = (item_id, entry["transaction_id"])
            old = updated.get(key)
            if old is None:
                inserted.add(key)
            updated[key] = {
                "item_id": item_id, "transaction_id": entry["transaction_id"],
                "account_id": entry["account_id"], "account_environment": environment,
                "merchant": entry.get("merchant_name"), "amount": entry["amount"],
                "date": entry["date"],
                "category": (entry.get("personal_finance_category") or {}).get("primary") or "Unknown",
                "custom_category": old["custom_category"] if old else None,
                "custom_flow_type": old["custom_flow_type"] if old else None,
                "excluded_from_dashboard": old["excluded_from_dashboard"] if old else False,
                "pending": entry["pending"], "plaid_removed": False,
            }
        removed = {row["transaction_id"] for row in params["p_removed"]}
        for entry in params["p_added"]:
            key = (item_id, entry["transaction_id"])
            pending_id = entry.get("pending_transaction_id")
            source = updated.get((item_id, pending_id))
            if (
                key in inserted and pending_id in removed and source and source["pending"]
                and not source["plaid_removed"] and not entry["pending"]
                and source["account_id"] == entry["account_id"]
            ):
                updated[key]["custom_category"] = source["custom_category"]
                if updated[key]["custom_flow_type"] is None:
                    updated[key]["custom_flow_type"] = source["custom_flow_type"]
        for ident in removed:
            if (item_id, ident) in updated:
                updated[(item_id, ident)]["plaid_removed"] = True
        self.rows = updated
        item["cursor"] = params["p_next_cursor"]
        self.receipts[batch_id] = deepcopy(params)
        self.bump(user_id, environment)
        if self.lose_response:
            self.lose_response = False
            raise TimeoutError("synthetic response lost after commit")
        return SimpleNamespace(data="applied")


class SyntheticSyncRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.loop = asyncio.new_event_loop()
        cls.addClassCleanup(cls.loop.close)
        cls.stack.enter_context(patch.dict(os.environ, {
            "PLAID_ENV": "sandbox", "DASHBOARD_PLAID_ENV": "sandbox",
            "DASHBOARD_DATA_SOURCE": "sqlite", "PLAID_SYNC_TOMBSTONES_ENABLED": "true",
            "PLAID_CLIENT_ID": "synthetic", "PLAID_SECRET": "synthetic",
            "PLAID_SANDBOX_CLIENT_ID": "synthetic", "PLAID_SANDBOX_SECRET": "synthetic",
            "PLAID_DEVELOPMENT_CLIENT_ID": "synthetic", "PLAID_DEVELOPMENT_SECRET": "synthetic",
            "PLAID_PRODUCTION_CLIENT_ID": "synthetic", "PLAID_PRODUCTION_SECRET": "synthetic",
            "SUPABASE_URL": "http://127.0.0.1:9", "SUPABASE_ANON_KEY": "synthetic",
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic", "SUPABASE_USER_ID": OWNER,
            "PLAID_TOKEN_ENCRYPTION_KEY": "synthetic",
        }))
        cls.stack.enter_context(patch(
            "socket.socket.connect", side_effect=AssertionError("Network forbidden")
        ))
        cls.stack.enter_context(patch(
            "socket.socket.connect_ex", side_effect=AssertionError("Network forbidden")
        ))
        cls.db = importlib.import_module("app.database")
        cls.replication = importlib.import_module("app.sqlite_replication")
        cls.supabase = importlib.import_module("app.supabase_client")
        cls.collector = importlib.import_module("app.plaid_sync")
        cls.auth = importlib.import_module("app.auth")
        cls.dashboard = importlib.import_module("app.dashboard_repository")

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(self.db, "DB_NAME", str(Path(temp) / "replica.db")))
        self.stack.enter_context(patch.object(self.db, "PLAID_SYNC_TOMBSTONES_ENABLED", True))
        self.stack.enter_context(patch.object(self.db, "SUPABASE_USER_ID", OWNER))
        self.stack.enter_context(patch.object(
            self.replication, "get_supabase_user_id", return_value=OWNER
        ))
        self.remote = SyntheticSupabase()
        self.stack.enter_context(patch.object(
            self.supabase, "get_supabase_client", return_value=self.remote
        ))
        self.owner = self.auth.AuthenticatedUser(OWNER, "synthetic")
        self.db.create_tables()
        self.replication.initialize_sqlite_replication()
        for environment in ("sandbox", "production"):
            self.replication.reconcile_sqlite(self.owner, environment)
        self.pages = []
        self.fetches = []
        self.app = self.make_app()

    def fetch(self, access_token, environment, cursor=None):
        self.fetches.append((access_token, environment, cursor))
        if not self.pages:
            raise AssertionError("Unexpected synthetic Plaid request")
        expected, response = self.pages.pop(0)
        self.assertEqual((access_token, environment, cursor), expected)
        if isinstance(response, Exception):
            raise response
        return response

    def make_app(self):
        app = FastAPI()

        def user(x_user: str = Header(...)):
            ids = {"owner": OWNER, "other": OTHER}
            if x_user not in ids:
                raise HTTPException(status_code=401)
            return self.auth.AuthenticatedUser(ids[x_user], "synthetic")

        def owner_only(current):
            if current.user_id != OWNER:
                raise HTTPException(status_code=403)

        errors = (
            self.replication.ReplicationError, self.db.ReplicaStaleError,
            self.supabase.SupabaseWriteError, self.collector.InvalidSyncPageError, ApiException,
        )

        @app.post("/sync/{environment}/{item_id}/{batch_id}")
        def sync(environment: str, item_id: str, batch_id: str, current=Depends(user)):
            owner_only(current)
            item = self.remote.items.get(item_id)
            if not item or (item["user"], item["environment"]) != (current.user_id, environment):
                raise HTTPException(status_code=404)
            cursor = item["cursor"]
            try:
                with closing(self.db.get_connection()) as conn:
                    prior = conn.execute(
                        "SELECT user_id, item_id, environment FROM sync_replication_batches "
                        "WHERE batch_id = ?", (batch_id,)
                    ).fetchone()
                if prior:
                    if prior != (current.user_id, item_id, environment):
                        raise HTTPException(status_code=409)
                    self.replication.recover_sqlite_batch(current, batch_id)
                    self.replication.reconcile_sqlite(current, environment)
                    return {"cursor": item["cursor"]}
                changes = self.collector.collect_transaction_updates(
                    self.fetch, item_id, environment, cursor
                )
                self.replication.commit_and_replicate(
                    current, item_id, environment, batch_id, cursor, changes
                )
                self.replication.reconcile_sqlite(current, environment)
            except errors as error:
                raise HTTPException(status_code=503, detail=str(error)) from error
            return {"cursor": item["cursor"]}

        @app.post("/recover/{environment}/{batch_id}")
        def recover(environment: str, batch_id: str, current=Depends(user)):
            owner_only(current)
            with closing(self.db.get_connection()) as conn:
                prior = conn.execute(
                    "SELECT user_id, environment FROM sync_replication_batches "
                    "WHERE batch_id = ?", (batch_id,)
                ).fetchone()
            if prior != (current.user_id, environment):
                raise HTTPException(status_code=404)
            try:
                self.replication.recover_sqlite_batch(current, batch_id)
                self.replication.reconcile_sqlite(current, environment)
            except errors as error:
                raise HTTPException(status_code=503, detail=str(error)) from error
            return {"recovered": True}

        @app.get("/totals/{environment}")
        def totals(environment: str, current=Depends(user)):
            owner_only(current)
            version = self.remote.version(current.user_id, environment)
            try:
                self.replication.reconcile_sqlite(current, environment)
                if self.remote.version(current.user_id, environment) != version:
                    raise self.replication.ReplicationError("Snapshot version changed.")
                rows = self.db.get_dashboard_transactions(environment=environment)
            except errors as error:
                raise HTTPException(status_code=503, detail=str(error)) from error
            return self.dashboard._summarize_finances(rows)

        return app

    def request(self, method, path, user="owner"):
        async def send():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, headers={"X-User": user})
        return self.loop.run_until_complete(send())

    def sync(self, environment, item_id, batch_id=None):
        batch_id = batch_id or str(uuid4())
        return batch_id, self.request("POST", f"/sync/{environment}/{item_id}/{batch_id}")

    def test_paginated_history_and_pending_to_posted_override(self):
        self.pages = [
            ((ITEM_A, "sandbox", None), page(
                added=[transaction("historic", date="2026-09-03"), transaction("pending", pending=True)],
                cursor="page-one", has_more=True,
            )),
            ((ITEM_A, "sandbox", "page-one"), page(
                added=[transaction("modified"), transaction("removed")], cursor="cursor-one",
            )),
        ]
        _, response = self.sync("sandbox", ITEM_A)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"cursor": "cursor-one"})
        self.remote.edit_category(ITEM_A, "pending", "TRAVEL")
        self.assertTrue(self.db.update_transaction_category("pending", ITEM_A, "TRAVEL"))
        self.pages = [
            ((ITEM_A, "sandbox", "cursor-one"), page(
                modified=[transaction("modified", amount=18)],
                cursor="page-two", has_more=True,
            )),
            ((ITEM_A, "sandbox", "page-two"), page(
                added=[transaction("posted", pending_transaction_id="pending")],
                removed=["pending", "removed"], cursor="cursor-two",
            )),
        ]
        _, response = self.sync("sandbox", ITEM_A)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"cursor": "cursor-two"})
        self.assertEqual(self.request("GET", "/totals/sandbox").json()["expenses"], 38)
        rows = self.db.get_recent_transactions()
        self.assertEqual({row[0] for row in rows}, {"historic", "modified", "posted"})
        self.assertEqual(next(row[6] for row in rows if row[0] == "posted"), "TRAVEL")
        self.pages = [((ITEM_A, "sandbox", "cursor-two"), page(
            added=[transaction("later", amount=7, date="2027-04-15")], cursor="cursor-three"
        ))]
        self.assertEqual(self.sync("sandbox", ITEM_A)[1].status_code, 200)
        self.assertEqual(self.request("GET", "/totals/sandbox").json()["expenses"], 45)
        self.assertIn("2026-09", self.db.get_available_months())
        self.assertEqual(len(self.remote.receipts), 3)

    def test_mutation_restarts_from_original_cursor_without_applying_partial_pages(self):
        self.pages = [
            ((ITEM_A, "sandbox", None), page(
                added=[transaction("discarded")], cursor="partial", has_more=True
            )),
            ((ITEM_A, "sandbox", "partial"), mutation_error()),
            ((ITEM_A, "sandbox", None), page(
                added=[transaction("kept")], cursor="final"
            )),
        ]
        _, response = self.sync("sandbox", ITEM_A)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([entry[2] for entry in self.fetches], [None, "partial", None])
        self.assertEqual(set(self.remote.rows), {(ITEM_A, "kept")})
        self.assertEqual(len(self.remote.calls), 1)

    def test_lost_response_and_duplicate_recovery_use_same_receipt(self):
        batch_id = str(uuid4())
        self.remote.lose_response = True
        self.pages = [((ITEM_A, "sandbox", None), page(
            added=[transaction("one")], cursor="cursor-one"
        ))]
        _, response = self.sync("sandbox", ITEM_A, batch_id)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 503)
        self.assertEqual(self.request("POST", f"/recover/production/{batch_id}").status_code, 404)
        self.assertEqual(self.sync("sandbox", ITEM_A, batch_id)[1].status_code, 200)
        self.assertEqual(self.request("POST", f"/recover/sandbox/{batch_id}").status_code, 200)
        self.assertEqual([call["p_batch_id"] for call in self.remote.calls], [batch_id, batch_id])
        self.assertEqual(len(self.remote.receipts), 1)
        self.assertEqual(self.request("GET", "/totals/sandbox").json()["expenses"], 10)

    def test_owner_item_and_environment_isolation(self):
        for environment, item_id, ident in (
            ("sandbox", ITEM_A, "a"), ("sandbox", ITEM_B, "b"),
            ("production", ITEM_PROD, "production"),
        ):
            self.pages = [((item_id, environment, None), page(
                added=[transaction(ident)], cursor=ident + "-cursor"
            ))]
            _, response = self.sync(environment, item_id)
            self.assertEqual(response.status_code, 200)
        other_row = deepcopy(self.remote.rows[(ITEM_A, "a")])
        other_row.update({"item_id": ITEM_OTHER, "amount": 999})
        self.remote.rows[(ITEM_OTHER, "a")] = other_row
        self.assertEqual(self.request("GET", "/totals/sandbox").json()["expenses"], 20)
        self.assertEqual(self.request("GET", "/totals/production").json()["expenses"], 10)
        self.assertEqual(self.request("GET", "/totals/sandbox", user="other").status_code, 403)
        self.assertEqual(self.request(
            "POST", f"/sync/sandbox/{ITEM_A}/{uuid4()}", user="other"
        ).status_code, 403)
        for environment, item_id in (("production", ITEM_A), ("sandbox", ITEM_OTHER)):
            _, response = self.sync(environment, item_id)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.remote.items[ITEM_OTHER]["cursor"], None)

    def test_partial_batch_failure_never_commits_or_advances_cursor(self):
        error = ApiException(status=500)
        error.body = json.dumps({"error_code": "INTERNAL_SERVER_ERROR"})
        self.pages = [
            ((ITEM_A, "sandbox", None), page(
                added=[transaction("partial")], cursor="partial", has_more=True
            )),
            ((ITEM_A, "sandbox", "partial"), error),
        ]
        _, response = self.sync("sandbox", ITEM_A)
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(self.remote.items[ITEM_A]["cursor"])
        self.assertEqual(self.remote.calls, [])
        self.assertEqual(self.request("GET", "/totals/sandbox").json()["expenses"], 0)

    def test_independent_category_conflict_and_unavailable_snapshot_fail_closed(self):
        self.pages = [((ITEM_A, "sandbox", None), page(
            added=[transaction("one")], cursor="one"
        ))]
        self.assertEqual(self.sync("sandbox", ITEM_A)[1].status_code, 200)
        self.remote.edit_category(ITEM_A, "one", "TRAVEL")
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 503)
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()
        self.remote.edit_category(ITEM_A, "one", None)
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 200)
        self.remote.fail_snapshot = True
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 503)
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()

    def test_snapshot_version_change_does_not_return_stale_totals(self):
        self.remote.after_snapshot = lambda: self.remote.bump(OWNER, "sandbox")
        response = self.request("GET", "/totals/sandbox")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 200)

    def test_independent_local_and_remote_category_edits_are_not_overwritten(self):
        self.pages = [((ITEM_A, "sandbox", None), page(
            added=[transaction("one")], cursor="one"
        ))]
        self.assertEqual(self.sync("sandbox", ITEM_A)[1].status_code, 200)
        self.assertTrue(self.db.update_transaction_category("one", ITEM_A, "TRAVEL"))
        self.remote.edit_category(ITEM_A, "one", "MEDICAL")
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 503)
        with closing(self.db.get_connection()) as conn:
            category = conn.execute(
                "SELECT custom_category FROM transactions WHERE item_id = ? AND id = ?",
                (ITEM_A, "one"),
            ).fetchone()[0]
        self.assertEqual(category, "TRAVEL")
        self.assertEqual(self.remote.rows[(ITEM_A, "one")]["custom_category"], "MEDICAL")

    def test_stale_cursor_conflict_leaves_batch_pending_and_totals_unavailable(self):
        self.remote.before_commit = lambda: self.remote.items[ITEM_A].update(cursor="rival")
        self.pages = [((ITEM_A, "sandbox", None), page(
            added=[transaction("not-committed")], cursor="mine"
        ))]
        _, response = self.sync("sandbox", ITEM_A)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.remote.items[ITEM_A]["cursor"], "rival")
        self.assertEqual(self.remote.rows, {})
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 503)

    @unittest.expectedFailure
    def test_unguarded_sqlite_read_detects_independent_remote_edit(self):
        self.pages = [((ITEM_A, "sandbox", None), page(
            added=[transaction("one")], cursor="one"
        ))]
        self.assertEqual(self.sync("sandbox", ITEM_A)[1].status_code, 200)
        self.remote.edit_category(ITEM_A, "one", "TRAVEL")
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()

    @unittest.expectedFailure
    def test_snapshot_race_invalidates_sqlite_freshness_marker(self):
        self.remote.after_snapshot = lambda: self.remote.bump(OWNER, "sandbox")
        self.assertEqual(self.request("GET", "/totals/sandbox").status_code, 503)
        with self.assertRaises(self.db.ReplicaStaleError):
            self.db.get_dashboard_transactions()


if __name__ == "__main__":
    unittest.main()
