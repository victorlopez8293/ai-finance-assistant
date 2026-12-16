import sqlite3


DB_NAME = "finance_assistant.db"
_ENVIRONMENTS = {"sandbox", "development", "production"}


def get_connection():
    return sqlite3.connect(DB_NAME)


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
            category TEXT,
            custom_category TEXT,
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
    excluded_expression = (
        "excluded_from_dashboard"
        if "excluded_from_dashboard" in column_names
        else "0"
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
            category,
            custom_category,
            excluded_from_dashboard
        )
        SELECT
            id,
            {item_expression},
            {environment_expression},
            merchant,
            amount,
            transaction_date,
            category,
            {custom_category_expression},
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
        if "excluded_from_dashboard" not in transaction_columns:
            cursor.execute(
                "ALTER TABLE transactions ADD COLUMN "
                "excluded_from_dashboard INTEGER NOT NULL DEFAULT 0"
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
        cursor = conn.cursor()
        if month:
            cursor.execute(
                """
                SELECT amount, category, custom_category
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  AND substr(transaction_date, 1, 7) = ?
                ORDER BY transaction_date, id
                """,
                (environment, month),
            )
        else:
            cursor.execute(
                """
                SELECT amount, category, custom_category
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                ORDER BY transaction_date, id
                """,
                (environment,),
            )
        return cursor.fetchall()
    finally:
        conn.close()


def get_recent_transactions(environment="sandbox"):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id,
                item_id,
                merchant,
                amount,
                transaction_date,
                category,
                custom_category
            FROM transactions
            WHERE environment = ?
              AND excluded_from_dashboard = 0
            ORDER BY transaction_date DESC
            LIMIT 10
            """,
            (environment,),
        )
        return cursor.fetchall()
    finally:
        conn.close()


def get_transactions_by_category(
    category,
    month=None,
    environment="sandbox",
):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        if month:
            cursor.execute(
                """
                SELECT merchant, amount, transaction_date
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  AND COALESCE(NULLIF(custom_category, ''), category) = ?
                  AND substr(transaction_date, 1, 7) = ?
                ORDER BY transaction_date DESC
                """,
                (environment, category, month),
            )
        else:
            cursor.execute(
                """
                SELECT merchant, amount, transaction_date
                FROM transactions
                WHERE environment = ?
                  AND excluded_from_dashboard = 0
                  AND COALESCE(NULLIF(custom_category, ''), category) = ?
                ORDER BY transaction_date DESC
                """,
                (environment, category),
            )
        return cursor.fetchall()
    finally:
        conn.close()


def update_transaction_category(
    transaction_id,
    item_id,
    category,
    environment="sandbox",
):
    if environment not in _ENVIRONMENTS:
        raise ValueError("Unsupported transaction environment.")
    if not item_id:
        raise ValueError("A Plaid Item ID is required.")
    if not category:
        raise ValueError("A transaction category is required.")

    conn = get_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE transactions
            SET custom_category = ?
            WHERE id = ? AND item_id = ? AND environment = ?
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
    if environment not in _ENVIRONMENTS:
        raise ValueError("Unsupported transaction environment.")
    if not item_id:
        raise ValueError("A Plaid Item ID is required.")

    conn = get_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE transactions
            SET custom_category = NULL
            WHERE id = ? AND item_id = ? AND environment = ?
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
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT DISTINCT substr(transaction_date, 1, 7)
            FROM transactions
            WHERE environment = ?
              AND excluded_from_dashboard = 0
            ORDER BY 1 DESC
            """,
            (environment,),
        )
        return [row[0] for row in cursor.fetchall()]
    finally:
        conn.close()
