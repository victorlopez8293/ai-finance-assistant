import json
import math
from contextlib import closing
from uuid import UUID, uuid4

from app import database
from app.auth import AuthenticatedUser
from app.supabase_client import (
    apply_supabase_transaction_batch,
    get_sqlite_replica_snapshot,
    get_supabase_user_id,
    get_transaction_scope_revision,
    normalize_transaction_batch,
)


class ReplicationError(Exception):
    pass


def initialize_sqlite_replication():
    if not database.PLAID_SYNC_TOMBSTONES_ENABLED:
        raise ReplicationError("SQLite replication is not enabled.")
    with closing(database.get_connection()) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_replication_batches (
                batch_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                environment TEXT NOT NULL,
                expected_cursor TEXT,
                payload TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('prepared', 'committed', 'applied'))
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS sync_one_pending_batch_per_item
            ON sync_replication_batches (environment, item_id)
            WHERE state <> 'applied'
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_transaction_state (
                environment TEXT NOT NULL,
                item_id TEXT NOT NULL,
                transaction_id TEXT NOT NULL,
                plaid_account_id TEXT,
                pending INTEGER,
                plaid_removed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (environment, item_id, transaction_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS replica_accounts (
                user_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                environment TEXT NOT NULL
                    CHECK (environment IN ('sandbox', 'development', 'production')),
                account_relationship_id TEXT NOT NULL,
                plaid_account_id TEXT NOT NULL,
                account_type TEXT,
                account_subtype TEXT,
                currency_code TEXT,
                PRIMARY KEY (
                    user_id,
                    environment,
                    item_id,
                    account_relationship_id
                ),
                UNIQUE (
                    user_id,
                    environment,
                    item_id,
                    plaid_account_id
                )
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS replica_accounts_lookup_idx
            ON replica_accounts (
                user_id,
                environment,
                item_id,
                plaid_account_id
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_replica_environments (
                environment TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('ready', 'reconciling')),
                generation TEXT NOT NULL
            )
        """)
        if database.PLAID_SYNC_REVISIONS_ENABLED:
            batch_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(sync_replication_batches)")
            }
            if "local_generation" not in batch_columns:
                conn.execute("ALTER TABLE sync_replication_batches ADD COLUMN local_generation TEXT")
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(sync_replica_environments)")
            }
            if "authoritative_revision" not in columns:
                conn.execute(
                    "ALTER TABLE sync_replica_environments ADD COLUMN authoritative_revision INTEGER"
                )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_transaction_baselines (
                    environment TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    transaction_id TEXT NOT NULL,
                    merchant TEXT,
                    amount REAL NOT NULL,
                    transaction_date TEXT NOT NULL,
                    category TEXT NOT NULL,
                    custom_category TEXT,
                    custom_flow_type TEXT,
                    excluded_from_dashboard INTEGER NOT NULL,
                    pending INTEGER NOT NULL,
                    plaid_removed INTEGER NOT NULL,
                    PRIMARY KEY (environment, item_id, transaction_id)
                )
            """)
            baseline_columns = {
                row[1] for row in conn.execute(
                    "PRAGMA table_info(sync_transaction_baselines)"
                )
            }
            if "custom_flow_type" not in baseline_columns:
                conn.execute(
                    "ALTER TABLE sync_transaction_baselines "
                    "ADD COLUMN custom_flow_type TEXT"
                )
            for table in ("transactions", "sync_transaction_state"):
                for operation in ("INSERT", "UPDATE", "DELETE"):
                    reference = "OLD" if operation == "DELETE" else "NEW"
                    conn.execute(f"""
                        CREATE TRIGGER IF NOT EXISTS sync_invalidate_{table}_{operation.lower()}
                        AFTER {operation} ON {table}
                        BEGIN
                            UPDATE sync_replica_environments
                            SET state = 'reconciling', generation = lower(hex(randomblob(16)))
                            WHERE environment = {reference}.environment;
                        END
                    """)
                conn.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS sync_invalidate_{table}_old_environment
                    AFTER UPDATE OF environment ON {table}
                    WHEN OLD.environment <> NEW.environment
                    BEGIN
                        UPDATE sync_replica_environments
                        SET state = 'reconciling', generation = lower(hex(randomblob(16)))
                        WHERE environment = OLD.environment;
                    END
                """)


def _validate_owner(user, environment):
    if not database.PLAID_SYNC_TOMBSTONES_ENABLED:
        raise ReplicationError("SQLite replication is not enabled.")
    if not isinstance(user, AuthenticatedUser) or user.user_id != get_supabase_user_id():
        raise ReplicationError("SQLite replication is restricted to its configured owner.")
    if environment not in {"sandbox", "development", "production"}:
        raise ReplicationError("A valid environment is required.")


def _validate_scope(user, item_id, environment, batch_id):
    _validate_owner(user, environment)
    if not item_id:
        raise ReplicationError("A valid Item is required.")
    try:
        return str(UUID(batch_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise ReplicationError("A valid replication batch ID is required.") from error


def _assert_batch_generation(conn, batch_id, user_id):
    row = conn.execute("""
        SELECT batch.local_generation, replica.generation, replica.state
        FROM sync_replication_batches AS batch
        JOIN sync_replica_environments AS replica
          ON replica.environment = batch.environment AND replica.user_id = batch.user_id
        WHERE batch.batch_id = ? AND batch.user_id = ?
    """, (batch_id, user_id)).fetchone()
    if not row or not row[0] or row[0] != row[1] or row[2] != "reconciling":
        raise ReplicationError("SQLite changed after this batch was staged; manual review is required.")


def _stage(user_id, item_id, environment, batch_id, expected_cursor, payload):
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    with closing(database.get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT user_id, item_id, environment, expected_cursor, payload, state "
            "FROM sync_replication_batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        if row:
            if row[:5] != (user_id, item_id, environment, expected_cursor, serialized):
                raise ReplicationError("The replication batch ID is already in use.")
            if database.PLAID_SYNC_REVISIONS_ENABLED and row[5] != "applied":
                _assert_batch_generation(conn, batch_id, user_id)
            return row[5]
        pending = conn.execute(
            "SELECT batch_id FROM sync_replication_batches "
            "WHERE item_id = ? AND environment = ? AND state <> 'applied'",
            (item_id, environment),
        ).fetchone()
        if pending:
            raise ReplicationError("An earlier batch requires replication or recovery.")
        ready = conn.execute(
            "SELECT 1 FROM sync_replica_environments "
            "WHERE environment = ? AND user_id = ? AND state = 'ready'",
            (environment, user_id),
        ).fetchone()
        if not ready:
            raise ReplicationError("SQLite replica requires reconciliation before syncing.")
        if database.PLAID_SYNC_REVISIONS_ENABLED:
            try:
                database.ensure_replica_fresh(conn, environment)
            except database.ReplicaStaleError as error:
                raise ReplicationError("SQLite replica revision is not current.") from error
        generation = str(uuid4())
        conn.execute(
            "UPDATE sync_replica_environments SET state = 'reconciling', generation = ? "
            "WHERE environment = ? AND user_id = ?",
            (generation, environment, user_id),
        )
        conn.execute(
            "INSERT INTO sync_replication_batches "
            "(batch_id, user_id, item_id, environment, expected_cursor, payload, state) "
            "VALUES (?, ?, ?, ?, ?, ?, 'prepared')",
            (batch_id, user_id, item_id, environment, expected_cursor, serialized),
        )
        if database.PLAID_SYNC_REVISIONS_ENABLED:
            conn.execute(
                "UPDATE sync_replication_batches SET local_generation = ? WHERE batch_id = ?",
                (generation, batch_id),
            )
        return "prepared"


def reconcile_sqlite(user, environment):
    _validate_owner(user, environment)
    generation = str(uuid4())
    with closing(database.get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT user_id FROM sync_replica_environments WHERE environment = ?",
            (environment,),
        ).fetchone()
        if existing and existing[0] != user.user_id:
            raise ReplicationError("SQLite replica belongs to another owner.")
        if conn.execute(
            "SELECT 1 FROM sync_replication_batches "
            "WHERE environment = ? AND state <> 'applied' LIMIT 1", (environment,)
        ).fetchone():
            raise ReplicationError("A sync batch requires recovery before reconciliation.")
        conn.execute("""
            INSERT INTO sync_replica_environments (environment, user_id, state, generation)
            VALUES (?, ?, 'reconciling', ?)
            ON CONFLICT (environment) DO UPDATE SET
                state = 'reconciling', generation = excluded.generation
        """, (environment, user.user_id, generation))

    snapshot = get_sqlite_replica_snapshot(user.user_id, environment)
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("user_id") != user.user_id
        or snapshot.get("environment") != environment
        or not isinstance(snapshot.get("transactions"), list)
    ):
        raise ReplicationError("Invalid SQLite replica snapshot scope.")
    if database.PLAID_SYNC_REVISIONS_ENABLED:
        revision = snapshot.get("revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ReplicationError("Invalid SQLite replica snapshot revision.")

    rows = {}
    accounts = snapshot.get("accounts", [])
    if not isinstance(accounts, list):
        raise ReplicationError("Invalid SQLite replica account scope.")
    for row in snapshot["transactions"]:
        if not isinstance(row, dict):
            raise ReplicationError("Invalid SQLite replica snapshot row.")
        if not {"merchant", "custom_category", "custom_flow_type"}.issubset(row):
            raise ReplicationError("Invalid SQLite replica snapshot row.")
        required_strings = ("item_id", "transaction_id", "account_id", "date", "category")
        if (
            any(not isinstance(row.get(key), str) or not row[key] for key in required_strings)
            or row.get("account_environment") != environment
            or not isinstance(row.get("amount"), (int, float))
            or isinstance(row["amount"], bool) or not math.isfinite(row["amount"])
            or any(not isinstance(row.get(key), bool)
                   for key in ("pending", "plaid_removed", "excluded_from_dashboard"))
            or not (row.get("merchant") is None or isinstance(row["merchant"], str))
            or not (row.get("custom_category") is None
                    or isinstance(row["custom_category"], str))
            or not (row.get("custom_flow_type") is None
                    or isinstance(row["custom_flow_type"], str))
            or not (
                row.get("account_relationship_id") is None
                or (
                    isinstance(row.get("account_relationship_id"), str)
                    and row["account_relationship_id"]
                )
            )
            or not (
                row.get("transaction_currency_code") is None
                or (
                    isinstance(row.get("transaction_currency_code"), str)
                    and row["transaction_currency_code"]
                )
            )
        ):
            raise ReplicationError("Invalid SQLite replica snapshot row.")
        key = (row["item_id"], row["transaction_id"])
        if key in rows:
            raise ReplicationError("Duplicate SQLite replica snapshot transaction.")
        rows[key] = row

    account_rows = {}
    for account in accounts:
        if not isinstance(account, dict):
            raise ReplicationError("Invalid SQLite replica account row.")
        required_strings = (
            "item_id",
            "account_relationship_id",
            "account_id",
            "account_environment",
        )
        if (
            any(
                not isinstance(account.get(key), str) or not account[key]
                for key in required_strings
            )
            or account.get("account_environment") != environment
            or any(
                account.get(key) is not None
                and not (
                    isinstance(account.get(key), str) and account[key]
                )
                for key in ("account_type", "account_subtype", "currency_code")
            )
        ):
            raise ReplicationError("Invalid SQLite replica account row.")
        key = (
            user.user_id,
            environment,
            account["item_id"],
            account["account_relationship_id"],
        )
        plaid_key = (
            user.user_id,
            environment,
            account["item_id"],
            account["account_id"],
        )
        if key in account_rows or any(
            existing[3] == plaid_key
            for existing in account_rows.values()
        ):
            raise ReplicationError("Duplicate SQLite replica account.")
        account_rows[key] = (
            account["item_id"],
            account["account_relationship_id"],
            account["account_id"],
            plaid_key,
            account.get("account_type"),
            account.get("account_subtype"),
            account.get("currency_code"),
        )

    with closing(database.get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        marker = conn.execute(
            "SELECT 1 FROM sync_replica_environments "
            "WHERE environment = ? AND user_id = ? AND state = 'reconciling' AND generation = ?",
            (environment, user.user_id, generation),
        ).fetchone()
        if not marker:
            raise ReplicationError("A newer SQLite reconciliation superseded this snapshot.")
        local_rows = conn.execute("""
            SELECT item_id, id, merchant, amount, transaction_date, category,
                   custom_category, custom_flow_type, excluded_from_dashboard
            FROM transactions WHERE environment = ?
        """, (environment,)).fetchall()
        for (item_id, transaction_id, merchant, amount, transaction_date, category,
             custom_category, custom_flow_type, excluded) in local_rows:
            row = rows.get((item_id, transaction_id))
            if not row:
                raise ReplicationError("A local transaction is absent from the remote snapshot.")
            local_values = (
                merchant, amount, transaction_date, category, custom_category,
                custom_flow_type, bool(excluded)
            )
            remote_values = (
                row["merchant"], row["amount"], row["date"], row["category"],
                row["custom_category"], row["custom_flow_type"],
                row["excluded_from_dashboard"],
            )
            baseline = None
            if database.PLAID_SYNC_REVISIONS_ENABLED:
                baseline = conn.execute("""
                    SELECT merchant, amount, transaction_date, category, custom_category,
                           custom_flow_type, excluded_from_dashboard, pending, plaid_removed
                    FROM sync_transaction_baselines
                    WHERE environment = ? AND item_id = ? AND transaction_id = ?
                """, (environment, item_id, transaction_id)).fetchone()
                for index, (local, remote) in enumerate(zip(local_values, remote_values)):
                    if local != remote and (not baseline or local != baseline[index]):
                        raise ReplicationError("A local transaction edit conflicts with the remote snapshot.")
            elif local_values[4:] != remote_values[4:]:
                raise ReplicationError("A local transaction edit conflicts with the remote snapshot.")
            state = conn.execute("""
                SELECT plaid_account_id, pending, plaid_removed FROM sync_transaction_state
                WHERE environment = ? AND item_id = ? AND transaction_id = ?
            """, (environment, item_id, transaction_id)).fetchone()
            if state and state[0] is not None and state[0] != row["account_id"]:
                raise ReplicationError("A local transaction account conflicts with the remote snapshot.")
            if state and database.PLAID_SYNC_REVISIONS_ENABLED:
                for index, key in ((1, "pending"), (2, "plaid_removed")):
                    local = state[index]
                    if local is not None and bool(local) != row[key] and (
                        not baseline or bool(local) != bool(baseline[index + 6])
                    ):
                        raise ReplicationError("A local transaction state conflicts with the remote snapshot.")

        conn.execute(
            """
            DELETE FROM replica_accounts
            WHERE user_id = ? AND environment = ?
            """,
            (user.user_id, environment),
        )
        for values in account_rows.values():
            conn.execute(
                """
                INSERT INTO replica_accounts (
                    user_id,
                    environment,
                    item_id,
                    account_relationship_id,
                    plaid_account_id,
                    account_type,
                    account_subtype,
                    currency_code
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user.user_id,
                    environment,
                    values[0],
                    values[1],
                    values[2],
                    values[4],
                    values[5],
                    values[6],
                ),
            )

        for (item_id, transaction_id), row in rows.items():
            conn.execute("""
                INSERT INTO transactions
                    (environment, item_id, id, merchant, amount, transaction_date,
                     currency_code, category, custom_category, custom_flow_type,
                     excluded_from_dashboard)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (environment, item_id, id) DO UPDATE SET
                    merchant = excluded.merchant, amount = excluded.amount,
                    transaction_date = excluded.transaction_date,
                    currency_code = excluded.currency_code,
                    category = excluded.category
            """, (
                environment, item_id, transaction_id, row["merchant"], row["amount"],
                row["date"], row.get("transaction_currency_code"),
                row["category"], row["custom_category"], row["custom_flow_type"],
                int(row["excluded_from_dashboard"]),
            ))
            conn.execute("""
                INSERT INTO sync_transaction_state
                    (environment, item_id, transaction_id, plaid_account_id, pending, plaid_removed)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (environment, item_id, transaction_id) DO UPDATE SET
                    plaid_account_id = excluded.plaid_account_id,
                    pending = excluded.pending, plaid_removed = excluded.plaid_removed
            """, (environment, item_id, transaction_id, row["account_id"],
                  int(row["pending"]), int(row["plaid_removed"])))
            if database.PLAID_SYNC_REVISIONS_ENABLED:
                conn.execute("""
                    UPDATE transactions
                    SET custom_category = ?, custom_flow_type = ?,
                        excluded_from_dashboard = ?
                    WHERE environment = ? AND item_id = ? AND id = ?
                """, (row["custom_category"], row["custom_flow_type"],
                      int(row["excluded_from_dashboard"]),
                      environment, item_id, transaction_id))
                conn.execute("""
                    INSERT INTO sync_transaction_baselines
                        (environment, item_id, transaction_id, merchant, amount,
                         transaction_date, category, custom_category, custom_flow_type,
                         excluded_from_dashboard, pending, plaid_removed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (environment, item_id, transaction_id) DO UPDATE SET
                        merchant = excluded.merchant,
                        amount = excluded.amount,
                        transaction_date = excluded.transaction_date,
                        category = excluded.category,
                        custom_category = excluded.custom_category,
                        custom_flow_type = excluded.custom_flow_type,
                        excluded_from_dashboard = excluded.excluded_from_dashboard,
                        pending = excluded.pending,
                        plaid_removed = excluded.plaid_removed
                """, (environment, item_id, transaction_id, row["merchant"], row["amount"],
                      row["date"], row["category"], row["custom_category"],
                      row["custom_flow_type"],
                      int(row["excluded_from_dashboard"]), int(row["pending"]),
                      int(row["plaid_removed"])))
        if database.PLAID_SYNC_REVISIONS_ENABLED:
            if get_transaction_scope_revision(user.user_id, environment) != revision:
                raise ReplicationError("The remote snapshot changed during reconciliation.")
            conn.execute(
                "UPDATE sync_replica_environments SET authoritative_revision = ?, generation = ? "
                "WHERE environment = ? AND user_id = ?",
                (revision, generation, environment, user.user_id),
            )
        conn.execute(
            "UPDATE sync_replica_environments SET state = 'ready' "
            "WHERE environment = ? AND user_id = ? AND generation = ?",
            (environment, user.user_id, generation),
        )


def _mark_committed(batch_id, user_id):
    with closing(database.get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        result = conn.execute(
            "UPDATE sync_replication_batches SET state = 'committed' "
            "WHERE batch_id = ? AND user_id = ? AND state = 'prepared'",
            (batch_id, user_id),
        )
        if not result.rowcount:
            row = conn.execute(
                "SELECT state FROM sync_replication_batches WHERE batch_id = ? AND user_id = ?",
                (batch_id, user_id),
            ).fetchone()
            if not row or row[0] not in {"committed", "applied"}:
                raise ReplicationError("The replication batch could not be confirmed.")


def _apply_committed(batch_id, user_id):
    with closing(database.get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT item_id, environment, payload, state FROM sync_replication_batches "
            "WHERE batch_id = ? AND user_id = ?",
            (batch_id, user_id),
        ).fetchone()
        if not row:
            raise ReplicationError("The replication batch was not found.")
        item_id, environment, serialized, state = row
        if state == "applied":
            return
        if state != "committed":
            raise ReplicationError("The Supabase batch has not been confirmed.")
        if database.PLAID_SYNC_REVISIONS_ENABLED:
            _assert_batch_generation(conn, batch_id, user_id)
        batch = json.loads(serialized)
        inserted = set()
        for kind in ("added", "modified"):
            for entry in batch[kind]:
                transaction_id = entry["transaction_id"]
                account_id = entry["account_id"]
                existing = conn.execute(
                    "SELECT 1 FROM transactions WHERE environment = ? AND item_id = ? AND id = ?",
                    (environment, item_id, transaction_id),
                ).fetchone()
                old_state = conn.execute(
                    "SELECT plaid_account_id FROM sync_transaction_state "
                    "WHERE environment = ? AND item_id = ? AND transaction_id = ?",
                    (environment, item_id, transaction_id),
                ).fetchone()
                if old_state and old_state[0] and old_state[0] != account_id:
                    raise ReplicationError("A replicated transaction changed accounts.")
                if not existing and kind == "added":
                    inserted.add(transaction_id)
                category = (entry.get("personal_finance_category") or {}).get("primary") or "Unknown"
                conn.execute("""
                    INSERT INTO transactions
                        (id, item_id, environment, merchant, amount, transaction_date, category)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (environment, item_id, id) DO UPDATE SET
                        merchant = excluded.merchant, amount = excluded.amount,
                        transaction_date = excluded.transaction_date, category = excluded.category
                """, (
                    transaction_id, item_id, environment, entry.get("merchant_name"),
                    entry["amount"], entry["date"], category,
                ))
                conn.execute("""
                    INSERT INTO sync_transaction_state
                        (environment, item_id, transaction_id, plaid_account_id, pending, plaid_removed)
                    VALUES (?, ?, ?, ?, ?, 0)
                    ON CONFLICT (environment, item_id, transaction_id) DO UPDATE SET
                        plaid_account_id = excluded.plaid_account_id,
                        pending = excluded.pending, plaid_removed = 0
                """, (environment, item_id, transaction_id, account_id, int(entry["pending"])))

        removed = {entry["transaction_id"] for entry in batch["removed"]}
        for entry in batch["added"]:
            pending_id = entry.get("pending_transaction_id")
            if (
                entry["transaction_id"] not in inserted
                or not pending_id
                or pending_id == entry["transaction_id"]
                or pending_id not in removed
                or entry["pending"]
            ):
                continue
            source = conn.execute("""
                SELECT transaction_row.custom_category,
                       transaction_row.custom_flow_type,
                       sync_state.plaid_account_id,
                       sync_state.pending, sync_state.plaid_removed
                FROM transactions AS transaction_row
                LEFT JOIN sync_transaction_state AS sync_state
                  ON sync_state.environment = transaction_row.environment
                 AND sync_state.item_id = transaction_row.item_id
                 AND sync_state.transaction_id = transaction_row.id
                WHERE transaction_row.environment = ? AND transaction_row.item_id = ?
                  AND transaction_row.id = ?
            """, (environment, item_id, pending_id)).fetchone()
            if source and (source[0] is not None or source[1] is not None):
                if source[2] != entry["account_id"] or source[3] != 1 or source[4] != 0:
                    raise ReplicationError(
                        "A pending transaction override requires manual reconciliation."
                    )
                if source[0] is not None:
                    conn.execute(
                        "UPDATE transactions SET custom_category = ? "
                        "WHERE environment = ? AND item_id = ? AND id = ? "
                        "AND custom_category IS NULL",
                        (source[0], environment, item_id, entry["transaction_id"]),
                    )
                if source[1] is not None:
                    conn.execute(
                        "UPDATE transactions SET custom_flow_type = ? "
                        "WHERE environment = ? AND item_id = ? AND id = ? "
                        "AND custom_flow_type IS NULL",
                        (source[1], environment, item_id, entry["transaction_id"]),
                    )
        for transaction_id in removed:
            conn.execute("""
                INSERT INTO sync_transaction_state
                    (environment, item_id, transaction_id, plaid_removed)
                VALUES (?, ?, ?, 1)
                ON CONFLICT (environment, item_id, transaction_id)
                DO UPDATE SET plaid_removed = 1
            """, (environment, item_id, transaction_id))
        conn.execute(
            "UPDATE sync_replication_batches SET state = 'applied' "
            "WHERE batch_id = ? AND user_id = ?",
            (batch_id, user_id),
        )


def commit_and_replicate(user, item_id, environment, batch_id, expected_cursor, batch):
    batch_id = _validate_scope(user, item_id, environment, batch_id)
    normalized = normalize_transaction_batch(batch)
    if not isinstance(normalized["next_cursor"], str) or not normalized["next_cursor"]:
        raise ReplicationError("A final nonempty cursor is required.")
    state = _stage(user.user_id, item_id, environment, batch_id, expected_cursor, normalized)
    if state == "applied":
        return
    if state == "prepared":
        apply_supabase_transaction_batch(
            batch_id, user.user_id, item_id, environment, expected_cursor, normalized
        )
        _mark_committed(batch_id, user.user_id)
    _apply_committed(batch_id, user.user_id)


def recover_sqlite_batch(user, batch_id):
    if not database.PLAID_SYNC_TOMBSTONES_ENABLED:
        raise ReplicationError("SQLite replication is not enabled.")
    if not isinstance(user, AuthenticatedUser) or user.user_id != get_supabase_user_id():
        raise ReplicationError("SQLite replication is restricted to its configured owner.")
    try:
        batch_id = str(UUID(batch_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise ReplicationError("A valid replication batch ID is required.") from error
    with closing(database.get_connection()) as conn:
        row = conn.execute(
            "SELECT item_id, environment, expected_cursor, payload "
            "FROM sync_replication_batches WHERE batch_id = ? AND user_id = ?",
            (batch_id, user.user_id),
        ).fetchone()
    if not row:
        raise ReplicationError("The replication batch was not found.")
    item_id, environment, expected_cursor, payload = row
    commit_and_replicate(
        user, item_id, environment, batch_id, expected_cursor, json.loads(payload)
    )
