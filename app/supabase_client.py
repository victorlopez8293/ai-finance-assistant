from functools import lru_cache
from httpx import HTTPError as HttpxError
from postgrest.exceptions import APIError
from uuid import UUID

from app.settings import (
    SUPABASE_ANON_KEY,
    SUPABASE_SERVICE_ROLE_KEY,
    SUPABASE_URL,
    SUPABASE_USER_ID,
)


class SupabaseNotConfiguredError(Exception):
    pass


class SupabaseConnectionError(Exception):
    pass


class SupabaseWriteError(Exception):
    pass


class SupabaseReadError(Exception):
    pass


def get_supabase_user_id():
    if not SUPABASE_USER_ID:
        raise SupabaseNotConfiguredError(
            "Set SUPABASE_USER_ID to an existing Supabase Auth user UUID."
        )

    try:
        return str(UUID(SUPABASE_USER_ID))
    except ValueError as error:
        raise SupabaseNotConfiguredError(
            "SUPABASE_USER_ID must be a valid Supabase Auth user UUID."
        ) from error


@lru_cache(maxsize=1)
def get_supabase_client():
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise SupabaseNotConfiguredError(
            "Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
        )

    from supabase import create_client

    return create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)


@lru_cache(maxsize=1)
def get_supabase_auth_client():
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise SupabaseNotConfiguredError(
            "Set SUPABASE_URL and SUPABASE_ANON_KEY."
        )

    from supabase import create_client

    return create_client(SUPABASE_URL, SUPABASE_ANON_KEY)


def get_supabase_user_client(access_token):
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise SupabaseNotConfiguredError(
            "Set SUPABASE_URL and SUPABASE_ANON_KEY."
        )
    if not access_token:
        raise SupabaseNotConfiguredError(
            "A verified Supabase access token is required."
        )

    from supabase import create_client

    client = create_client(SUPABASE_URL, SUPABASE_ANON_KEY)
    client.postgrest.auth(access_token)
    return client


def _execute(query, operation):
    try:
        return query.execute()
    except (APIError, HttpxError, TimeoutError) as error:
        raise SupabaseWriteError(
            f"Supabase {operation} failed."
        ) from error


def _get_row_id(response, operation):
    rows = response.data
    if isinstance(rows, dict):
        row = rows
    elif isinstance(rows, list) and rows:
        row = rows[0]
    else:
        row = None

    if not isinstance(row, dict) or not row.get("id"):
        raise SupabaseWriteError(
            f"Supabase did not return an ID for {operation}."
        )

    return row["id"]


def upsert_plaid_item(user_id, plaid_item_id):
    response = _execute(
        get_supabase_client()
        .table("plaid_items")
        .upsert(
            {
                "user_id": user_id,
                "plaid_item_id": plaid_item_id,
                "status": "active",
            },
            on_conflict="user_id,plaid_item_id",
        )
        .select("id"),
        "Plaid item upsert",
    )
    return _get_row_id(response, "Plaid item upsert")


def upsert_supabase_account(user_id, item_id, account):
    plaid_account_id = account.get("account_id")
    name = account.get("name")
    account_type = account.get("type")
    if not plaid_account_id or not name or not account_type:
        raise SupabaseWriteError(
            "Plaid account is missing its ID, name, or type."
        )

    balances = account.get("balances") or {}
    response = _execute(
        get_supabase_client()
        .table("accounts")
        .upsert(
            {
                "user_id": user_id,
                "item_id": item_id,
                "plaid_account_id": plaid_account_id,
                "name": name,
                "official_name": account.get("official_name"),
                "mask": account.get("mask"),
                "type": account_type,
                "subtype": account.get("subtype"),
                "currency_code": (
                    balances.get("iso_currency_code")
                    or balances.get("unofficial_currency_code")
                ),
                "is_active": True,
            },
            on_conflict="item_id,plaid_account_id",
        )
        .select("id"),
        "account upsert",
    )
    return _get_row_id(response, "account upsert")


def upsert_supabase_transaction(
    user_id,
    item_id,
    account_id,
    transaction,
):
    required_fields = (
        "transaction_id",
        "amount",
        "date",
    )
    if any(field not in transaction for field in required_fields):
        raise SupabaseWriteError(
            "Plaid transaction is missing a required field."
        )

    category = (
        transaction.get("personal_finance_category") or {}
    ).get("primary", "Unknown")
    response = _execute(
        get_supabase_client()
        .table("transactions")
        .upsert(
            {
                "user_id": user_id,
                "item_id": item_id,
                "account_id": account_id,
                "plaid_transaction_id": transaction["transaction_id"],
                "merchant": transaction.get("merchant_name"),
                "amount": transaction["amount"],
                "currency_code": transaction.get("iso_currency_code"),
                "transaction_date": transaction["date"],
                "category": category,
                "pending": transaction.get("pending", False),
            },
            on_conflict="item_id,plaid_transaction_id",
        )
        .select("id"),
        "transaction upsert",
    )
    _get_row_id(response, "transaction upsert")


def get_supabase_recent_transactions(user_id, access_token):
    client = get_supabase_user_client(access_token)
    try:
        response = (
            client.table("transactions")
            .select("merchant,amount,transaction_date")
            .eq("user_id", user_id)
            .order("transaction_date", desc=True)
            .limit(10)
            .execute()
        )
    except (APIError, HttpxError, TimeoutError) as error:
        raise SupabaseReadError(
            "Supabase recent transactions read failed."
        ) from error

    return [
        (
            transaction.get("merchant"),
            float(transaction["amount"]),
            transaction.get("transaction_date"),
        )
        for transaction in response.data
    ]


def check_supabase_connection():
    client = get_supabase_client()
    user_id = get_supabase_user_id()

    try:
        client.table("profiles").select("user_id").eq(
            "user_id",
            user_id,
        ).limit(1).execute()
    except APIError as error:
        raise SupabaseConnectionError(
            "Supabase connection check failed."
        ) from error
    except HttpxError as error:
        raise SupabaseConnectionError(
            "Supabase connection check failed."
        ) from error
    except TimeoutError as error:
        raise SupabaseConnectionError(
            "Supabase connection check failed."
        ) from error
