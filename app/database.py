import sqlite3

DB_NAME = "finance_assistant.db"


def get_connection():
    return sqlite3.connect(DB_NAME)


def create_tables():

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS transactions (
        id TEXT PRIMARY KEY,
        merchant TEXT,
        amount REAL,
        transaction_date TEXT,
        category TEXT
    )
    """)

    conn.commit()
    conn.close()


def save_transaction(
    transaction_id,
    merchant,
    amount,
    transaction_date,
    category
):

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
    INSERT OR REPLACE INTO transactions
    (
        id,
        merchant,
        amount,
        transaction_date,
        category
    )
    VALUES (?, ?, ?, ?, ?)
    """,
    (
        transaction_id,
        merchant,
        amount,
        transaction_date,
        category
    ))

    conn.commit()
    conn.close()

def get_dashboard_data(month=None):

    conn = get_connection()
    cursor = conn.cursor()

    if month:

        cursor.execute("""
        SELECT category,
               SUM(amount)
        FROM transactions
        WHERE substr(
            transaction_date,
            1,
            7
        ) = ?
        GROUP BY category
        """, (month,))

    else:

        cursor.execute("""
        SELECT category,
               SUM(amount)
        FROM transactions
        GROUP BY category
        """)

    results = cursor.fetchall()

    conn.close()

    return results

def get_recent_transactions():

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
    SELECT merchant,
           amount,
           transaction_date
    FROM transactions
    ORDER BY transaction_date DESC
    LIMIT 10
    """)

    results = cursor.fetchall()

    conn.close()

    return results

def get_transactions_by_category(category, month=None):

    conn = get_connection()
    cursor = conn.cursor()

    if month:

        cursor.execute("""
        SELECT merchant,
               amount,
               transaction_date
        FROM transactions
        WHERE category = ?
          AND substr(transaction_date, 1, 7) = ?
        ORDER BY transaction_date DESC
        """, (category, month))

    else:

        cursor.execute("""
        SELECT merchant,
               amount,
               transaction_date
        FROM transactions
        WHERE category = ?
        ORDER BY transaction_date DESC
        """, (category,))

    results = cursor.fetchall()

    conn.close()

    return results

def get_available_months():

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
    SELECT DISTINCT
        substr(transaction_date, 1, 7)
    FROM transactions
    ORDER BY 1 DESC
    """)

    results = cursor.fetchall()

    conn.close()

    return [row[0] for row in results]