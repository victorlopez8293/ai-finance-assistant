import sqlite3
from datetime import datetime, timedelta
from uuid import UUID

from app.settings import (
    PLAID_SYNC_REVISIONS_ENABLED,
    PLAID_SYNC_TOMBSTONES_ENABLED,
    SUPABASE_USER_ID,
)


DB_NAME = "finance_assistant.db"
_ENVIRONMENTS = {"sandbox", "development", "production"}


class ReplicaStaleError(Exception):
    pass


def get_connection():
    return sqlite3.connect(DB_NAME)


def ensure_replica_fresh(conn, environment):
    if not PLAID_SYNC_TOMBSTONES_ENABLED:
        if PLAID_SYNC_REVISIONS_ENABLED:
            raise ReplicaStaleError("Revision checking requires SQLite replication.")
        return
    names = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('sync_replication_batches', 'sync_transaction_state', "
            "'sync_replica_environments', 'replica_accounts')"
        )
    }
    if names != {
        "sync_replication_batches", "sync_transaction_state",
        "sync_replica_environments", "replica_accounts"
    }:
        raise ReplicaStaleError("SQLite replication storage is not initialized.")
    try:
        owner_id = str(UUID(SUPABASE_USER_ID))
    except (TypeError, ValueError, AttributeError) as error:
        raise ReplicaStaleError("SQLite replica owner is not configured.") from error
    marker = conn.execute(
        "SELECT * FROM sync_replica_environments "
        "WHERE environment = ? AND user_id = ? AND state = 'ready'",
        (environment, owner_id),
    ).fetchone()
    if not marker:
        raise ReplicaStaleError("SQLite replica requires reconciliation.")
    if conn.execute(
        "SELECT 1 FROM sync_replication_batches "
        "WHERE environment = ? AND state <> 'applied' LIMIT 1",
        (environment,),
    ).fetchone():
        raise ReplicaStaleError("SQLite replication is pending or requires recovery.")
    if PLAID_SYNC_REVISIONS_ENABLED:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(sync_replica_environments)")
        }
        if "authoritative_revision" not in columns:
            raise ReplicaStaleError("SQLite replica revision storage is not initialized.")
        stored_revision = conn.execute(
            "SELECT authoritative_revision FROM sync_replica_environments "
            "WHERE environment = ? AND user_id = ?",
            (environment, owner_id),
        ).fetchone()[0]
        from app.supabase_client import (
            SupabaseNotConfiguredError,
            SupabaseWriteError,
            get_transaction_scope_revision,
        )
        try:
            remote_revision = get_transaction_scope_revision(owner_id, environment)
        except (SupabaseNotConfiguredError, SupabaseWriteError) as error:
            raise ReplicaStaleError("SQLite replica revision could not be verified.") from error
        if stored_revision is None or stored_revision != remote_revision:
            raise ReplicaStaleError("SQLite replica revision is outdated.")


def _active_transaction_filter():
    if not PLAID_SYNC_TOMBSTONES_ENABLED:
        return ""
    return """
        AND NOT EXISTS (
            SELECT 1 FROM sync_transaction_state AS sync_state
            WHERE sync_state.environment = transactions.environment
              AND sync_state.item_id = transactions.item_id
              AND sync_state.transaction_id = transactions.id
              AND sync_state.plaid_removed = 1
        )
    """


def _begin_dashboard_read(conn, environment, write=False):
    if PLAID_SYNC_TOMBSTONES_ENABLED or PLAID_SYNC_REVISIONS_ENABLED:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        ensure_replica_fresh(conn, environment)


def _finish_dashboard_read(conn, environment, rows):
    if PLAID_SYNC_REVISIONS_ENABLED:
        ensure_replica_fresh(conn, environment)
    return rows


def _create_transactions_table(cursor, table_name="transactions"):
    cursor.execute(
        f"""
        CREATE TABLE {table_name} (
            id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            environment TEXT NOT NULL
                CHECK (environment IN ('sandbox', 'development', 'production')),
            merchant TEXT,
            amount REAL,
            transaction_date TEXT,
            currency_code TEXT,
            category TEXT,
            custom_category TEXT,
            custom_flow_type TEXT,
            excluded_from_dashboard INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (environment, item_id, id)
        )
        """
    )


def _migrate_transactions_table(cursor):
    cursor.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name = 'transactions'"
    )
    if cursor.fetchone() is None:
        _create_transactions_table(cursor)
        return

    cursor.execute("PRAGMA table_info(transactions)")
    columns = cursor.fetchall()
    column_names = {column[1] for column in columns}
    primary_key = [
        name
        for _, name in sorted(
            (column[5], column[1])
            for column in columns
            if column[5]
        )
    ]
    if (
        "environment" in column_names
        and "item_id" in column_names
        and primary_key == ["environment", "item_id", "id"]
    ):
        return

    environment_expression = (
        "COALESCE(environment, 'sandbox')"
        if "environment" in column_names
        else "'sandbox'"
    )
    item_expression = (
        "COALESCE(item_id, 'legacy-unassigned')"
        if "item_id" in column_names
        else "'legacy-unassigned'"
    )
    custom_category_expression = (
        "custom_category"
        if "custom_category" in column_names
        else "NULL"
    )
    custom_flow_type_expression = (
        "custom_flow_type"
        if "custom_flow_type" in column_names
        else "NULL"
    )
    excluded_expression = (
        "excluded_from_dashboard"
        if "excluded_from_dashboard" in column_names
        else "0"
    )
    currency_expression = (
        "currency_code"
        if "currency_code" in column_names
        else "NULL"
    )
    _create_transactions_table(cursor, "transactions_environment_migration")
    cursor.execute(
        f"""
        INSERT INTO transactions_environment_migration (
            id,
            item_id,
            environment,
            merchant,
            amount,
            transaction_date,
            currency_code,
            category,
            custom_category,
            custom_flow_type,
            excluded_from_dashboard
        )
        SELECT
            id,
            {item_expression},
            {environment_expression},
            merchant,
            amount,
            transaction_date,
            {currency_expression},
            category,
            {custom_category_expression},
            {custom_flow_type_expression},
            {excluded_expression}
        FROM transactions
        """
    )
    cursor.execute("DROP TABLE transactions")
    cursor.execute(
        "ALTER TABLE transactions_environment_migration "
        "RENAME TO transactions"
    )


def create_tables():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN")
        _migrate_transactions_table(cursor)
        cursor.execute("PRAGMA table_info(transactions)")
        transaction_columns = {column[1] for column in cursor.fetchall()}
        if "custom_category" not in transaction_columns:
            cursor.execute(
                "ALTER TABLE transactions ADD COLUMN custom_category TEXT"
            )
        if "custom_flow_type" not in transaction_columns:
            cursor.execute(
                "ALTER TABLE transactions ADD COLUMN custom_flow_type TEXT"
            )
        if "excluded_from_dashboard" not in transaction_columns:
            cursor.execute(
                "ALTER TABLE transactions ADD COLUMN "
                "excluded_from_dashboard INTEGER NOT NULL DEFAULT 0"
            )
        if "currency_code" not in transaction_columns:
            cursor.execute(
                "ALTER TABLE transactions ADD COLUMN currency_code TEXT"
            )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS transactions_environment_date_idx
            ON transactions (environment, transaction_date DESC)
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS transactions_environment_category_date_idx
            ON transactions (environment, category, transaction_date DESC)
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_transaction(
    transaction_id,
    merchant,
    amount,
    transaction_date,
    category,
    environment="sandbox",
    item_id="legacy-unassigned",
):
    if PLAID_SYNC_REVISIONS_ENABLED:
        raise ReplicaStaleError("Legacy transaction writes are disabled in revision mode.")
    if environment not in _ENVIRONMENTS:
        raise ValueError("Unsupported transaction environment.")
    if not item_id:
        raise ValueError("A Plaid Item ID is required.")

    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO transactions (
                id,
                item_id,
                environment,
                merchant,
                amount,
                transaction_date,
                category
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (environment, item_id, id) DO UPDATE SET
                merchant = excluded.merchant,
                amount = excluded.amount,
                transaction_date = excluded.transaction_date,
                category = excluded.category
            """,
            (
                transaction_id,
                item_id,
                environment,
                merchant,
                amount,
                transaction_date,
                category,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_dashboard_transactions(month=None, environment="sandbox"):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        cursor = conn.cursor()
        if month:
            cursor.execute(
                f"""
                SELECT amount, category, custom_category
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  {_active_transaction_filter()}
                  AND substr(transaction_date, 1, 7) = ?
                ORDER BY transaction_date, id
                """,
                (environment, month),
            )
        else:
            cursor.execute(
                f"""
                SELECT amount, category, custom_category
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  {_active_transaction_filter()}
                ORDER BY transaction_date, id
                """,
                (environment,),
            )
        return _finish_dashboard_read(conn, environment, cursor.fetchall())
    finally:
        conn.close()


def get_recent_transactions(environment="sandbox"):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT
                id,
                item_id,
                merchant,
                amount,
                transaction_date,
                category,
                custom_category,
                custom_flow_type
            FROM transactions
            WHERE environment = ?
              AND excluded_from_dashboard = 0
              {_active_transaction_filter()}
            ORDER BY transaction_date DESC
            LIMIT 10
            """,
            (environment,),
        )
        return _finish_dashboard_read(conn, environment, cursor.fetchall())
    finally:
        conn.close()


def get_monthly_transactions(month, environment="sandbox"):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        cursor = conn.cursor()
        if PLAID_SYNC_TOMBSTONES_ENABLED:
            account_fields = (
                "sync_state.plaid_account_id, "
                "sync_state.pending, "
                "replica_account.account_type, "
                "replica_account.account_subtype"
            )
            account_join = """
                LEFT JOIN sync_transaction_state AS sync_state
                  ON sync_state.environment = transactions.environment
                 AND sync_state.item_id = transactions.item_id
                 AND sync_state.transaction_id = transactions.id
                LEFT JOIN replica_accounts AS replica_account
                  ON replica_account.environment = transactions.environment
                 AND replica_account.item_id = transactions.item_id
                 AND replica_account.plaid_account_id = sync_state.plaid_account_id
                 AND replica_account.user_id = ?
            """
            query_params = (SUPABASE_USER_ID, environment, month)
        else:
            account_fields = "NULL, NULL, NULL, NULL"
            account_join = ""
            query_params = (environment, month)
        cursor.execute(
            f"""
            SELECT
                transactions.id,
                transactions.item_id,
                transactions.merchant,
                transactions.amount,
                transactions.transaction_date,
                transactions.category,
                transactions.custom_category,
                transactions.custom_flow_type,
                {account_fields}
            FROM transactions
            {account_join}
            WHERE transactions.environment = ?
              AND transactions.excluded_from_dashboard = 0
              {_active_transaction_filter()}
              AND substr(transactions.transaction_date, 1, 7) = ?
            ORDER BY transactions.transaction_date DESC, transactions.id
            """,
            query_params,
        )
        return _finish_dashboard_read(conn, environment, cursor.fetchall())
    finally:
        conn.close()


def get_monthly_transaction_context(month, environment="sandbox"):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        if PLAID_SYNC_TOMBSTONES_ENABLED:
            cursor = conn.execute(
                f"""
                SELECT
                    transactions.id,
                    transactions.item_id,
                    transactions.amount,
                    transactions.transaction_date,
                    transactions.category,
                    transactions.custom_category,
                    transactions.custom_flow_type,
                    transactions.currency_code,
                    sync_state.pending,
                    sync_state.plaid_account_id,
                    replica_account.account_relationship_id,
                    replica_account.account_type,
                    replica_account.account_subtype,
                    replica_account.currency_code
                FROM transactions
                LEFT JOIN sync_transaction_state AS sync_state
                  ON sync_state.environment = transactions.environment
                 AND sync_state.item_id = transactions.item_id
                 AND sync_state.transaction_id = transactions.id
                LEFT JOIN replica_accounts AS replica_account
                  ON replica_account.environment = transactions.environment
                 AND replica_account.item_id = transactions.item_id
                 AND replica_account.plaid_account_id = sync_state.plaid_account_id
                 AND replica_account.user_id = ?
                WHERE transactions.environment = ?
                  AND transactions.excluded_from_dashboard = 0
                  {_active_transaction_filter()}
                  AND substr(transactions.transaction_date, 1, 7) = ?
                ORDER BY transactions.transaction_date DESC, transactions.id
                """,
                (SUPABASE_USER_ID, environment, month),
            )
        else:
            cursor = conn.execute(
                """
                SELECT
                    id,
                    item_id,
                    amount,
                    transaction_date,
                    category,
                    custom_category,
                    custom_flow_type,
                    currency_code,
                    NULL,
                    NULL,
                    NULL,
                    NULL,
                    NULL,
                    NULL
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  AND substr(transaction_date, 1, 7) = ?
                ORDER BY transaction_date DESC, id
                """,
                (environment, month),
            )
        return _finish_dashboard_read(conn, environment, cursor.fetchall())
    finally:
        conn.close()


def get_dashboard_transaction_context(month=None, environment="sandbox"):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        if month:
            try:
                start = datetime.strptime(month + "-01", "%Y-%m-%d")
            except ValueError:
                return _finish_dashboard_read(conn, environment, [])
            next_month = (
                datetime(start.year + 1, 1, 1)
                if start.month == 12
                else datetime(start.year, start.month + 1, 1)
            )
            start_bound = (start - timedelta(days=3)).strftime("%Y-%m-%d")
            end_bound = (next_month + timedelta(days=3)).strftime("%Y-%m-%d")
            date_filter = "AND transactions.transaction_date >= ? AND transactions.transaction_date < ?"
            date_params = (start_bound, end_bound)
        else:
            date_filter = ""
            date_params = ()
        if PLAID_SYNC_TOMBSTONES_ENABLED:
            account_fields = (
                "sync_state.plaid_account_id, "
                "replica_account.account_relationship_id, "
                "replica_account.account_type, "
                "replica_account.account_subtype, "
                "replica_account.currency_code"
            )
            pending_field = "sync_state.pending"
            account_join = """
                LEFT JOIN sync_transaction_state AS sync_state
                  ON sync_state.environment = transactions.environment
                 AND sync_state.item_id = transactions.item_id
                 AND sync_state.transaction_id = transactions.id
                LEFT JOIN replica_accounts AS replica_account
                  ON replica_account.environment = transactions.environment
                 AND replica_account.item_id = transactions.item_id
                 AND replica_account.plaid_account_id = sync_state.plaid_account_id
                 AND replica_account.user_id = ?
            """
            params = (
                SUPABASE_USER_ID,
                environment,
                *date_params,
            )
        else:
            account_fields = "NULL, NULL, NULL, NULL, NULL"
            pending_field = "NULL"
            account_join = ""
            params = (environment, *date_params)
        rows = conn.execute(
            f"""
            SELECT
                transactions.id,
                transactions.item_id,
                transactions.amount,
                transactions.transaction_date,
                transactions.category,
                transactions.custom_category,
                transactions.custom_flow_type,
                transactions.currency_code,
                {pending_field},
                {account_fields}
            FROM transactions
            {account_join}
            WHERE transactions.environment = ?
              AND transactions.excluded_from_dashboard = 0
              {_active_transaction_filter()}
              {date_filter}
            ORDER BY transactions.transaction_date, transactions.id
            """,
            params,
        ).fetchall()
        return _finish_dashboard_read(conn, environment, rows)
    finally:
        conn.close()


def get_transaction_classification_context(
    transaction_id,
    item_id,
    environment="sandbox",
):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        date_row = conn.execute(
            f"""
            SELECT transaction_date
            FROM transactions
            WHERE environment = ? AND item_id = ? AND id = ?
              {_active_transaction_filter()}
              AND excluded_from_dashboard = 0
            """,
            (environment, item_id, transaction_id),
        ).fetchone()
        if not date_row:
            return _finish_dashboard_read(conn, environment, [])
        date_params = (
            date_row[0],
            date_row[0],
        )
        if PLAID_SYNC_TOMBSTONES_ENABLED:
            account_fields = (
                "sync_state.plaid_account_id, "
                "replica_account.account_relationship_id, "
                "replica_account.account_type, "
                "replica_account.account_subtype, "
                "replica_account.currency_code"
            )
            account_join = """
                LEFT JOIN sync_transaction_state AS sync_state
                  ON sync_state.environment = transactions.environment
                 AND sync_state.item_id = transactions.item_id
                 AND sync_state.transaction_id = transactions.id
                LEFT JOIN replica_accounts AS replica_account
                  ON replica_account.environment = transactions.environment
                 AND replica_account.item_id = transactions.item_id
                 AND replica_account.plaid_account_id = sync_state.plaid_account_id
                 AND replica_account.user_id = ?
            """
            params = (
                SUPABASE_USER_ID,
                environment,
                *date_params,
            )
            pending_field = "sync_state.pending"
        else:
            account_fields = "NULL, NULL, NULL, NULL, NULL"
            account_join = ""
            pending_field = "NULL"
            params = (environment, *date_params)
        rows = conn.execute(
            f"""
            SELECT
                transactions.id,
                transactions.item_id,
                transactions.amount,
                transactions.transaction_date,
                transactions.category,
                transactions.custom_category,
                transactions.custom_flow_type,
                transactions.currency_code,
                {pending_field},
                {account_fields}
            FROM transactions
            {account_join}
            WHERE transactions.environment = ?
              AND transactions.excluded_from_dashboard = 0
              {_active_transaction_filter()}
              AND transactions.transaction_date >= date(?, '-3 days')
              AND transactions.transaction_date <= date(?, '+3 days')
            ORDER BY transactions.transaction_date, transactions.id
            """,
            params,
        ).fetchall()
        return _finish_dashboard_read(conn, environment, rows)
    finally:
        conn.close()


def get_transactions_by_category(
    category,
    month=None,
    environment="sandbox",
):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        cursor = conn.cursor()
        if month:
            cursor.execute(
                f"""
                SELECT merchant, amount, transaction_date
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  {_active_transaction_filter()}
                  AND COALESCE(NULLIF(custom_category, ''), category) = ?
                  AND substr(transaction_date, 1, 7) = ?
                ORDER BY transaction_date DESC
                """,
                (environment, category, month),
            )
        else:
            cursor.execute(
                f"""
                SELECT merchant, amount, transaction_date
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  {_active_transaction_filter()}
                  AND COALESCE(NULLIF(custom_category, ''), category) = ?
                ORDER BY transaction_date DESC
                """,
                (environment, category),
            )
        return _finish_dashboard_read(conn, environment, cursor.fetchall())
    finally:
        conn.close()


def update_transaction_category(
    transaction_id,
    item_id,
    category,
    environment="sandbox",
):
    if PLAID_SYNC_REVISIONS_ENABLED:
        raise ReplicaStaleError("Category edits require the revision-checked remote writer.")
    if environment not in _ENVIRONMENTS:
        raise ValueError("Unsupported transaction environment.")
    if not item_id:
        raise ValueError("A Plaid Item ID is required.")
    if not category:
        raise ValueError("A transaction category is required.")

    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment, write=True)
        cursor = conn.execute(
            f"""
            UPDATE transactions
            SET custom_category = ?
            WHERE id = ? AND item_id = ? AND environment = ?
              {_active_transaction_filter()}
            """,
            (category, transaction_id, item_id, environment),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reset_transaction_category(
    transaction_id,
    item_id,
    environment="sandbox",
):
    if PLAID_SYNC_REVISIONS_ENABLED:
        raise ReplicaStaleError("Category edits require the revision-checked remote writer.")
    if environment not in _ENVIRONMENTS:
        raise ValueError("Unsupported transaction environment.")
    if not item_id:
        raise ValueError("A Plaid Item ID is required.")

    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment, write=True)
        cursor = conn.execute(
            f"""
            UPDATE transactions
            SET custom_category = NULL
            WHERE id = ? AND item_id = ? AND environment = ?
              {_active_transaction_filter()}
            """,
            (transaction_id, item_id, environment),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_available_months(environment="sandbox"):
    conn = get_connection()
    try:
        _begin_dashboard_read(conn, environment)
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT DISTINCT substr(transaction_date, 1, 7)
            FROM transactions
            WHERE environment = ?
              AND excluded_from_dashboard = 0
              {_active_transaction_filter()}
            ORDER BY 1 DESC
            """,
            (environment,),
        )
        return [
            row[0] for row in _finish_dashboard_read(conn, environment, cursor.fetchall())
        ]
    finally:
        conn.close()
