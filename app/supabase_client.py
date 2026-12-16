from functools import lru_cache
from httpx import HTTPError as HttpxError
from postgrest.exceptions import APIError
from uuid import UUID

from app.settings import (
    DASHBOARD_PLAID_ENV,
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


def upsert_supabase_account(
    user_id,
    item_id,
    account,
    environment="sandbox",
):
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
                "environment": environment,
                "plaid_account_id": plaid_account_id,
                "name": name,
                "official_name": account.get("official_name"),
                "mask": account.get("mask"),
                "persistent_account_id": account.get("persistent_account_id"),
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


def get_supabase_active_accounts(user_id, environment):
    try:
        response = (
            get_supabase_client()
            .table("accounts")
            .select(
                "id,item_id,persistent_account_id,name,official_name,mask,"
                "type,subtype,plaid_items!accounts_item_owner_fk!inner("
                "plaid_item_id,institution_id,institution_name,environment,status)"
            )
            .eq("user_id", user_id)
            .eq("environment", environment)
            .eq("is_active", True)
            .eq("plaid_items.status", "active")
            .execute()
        )
    except (APIError, HttpxError, TimeoutError) as error:
        raise SupabaseReadError(
            "Supabase active accounts read failed."
        ) from error
    return response.data or []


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
    if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
        raise SupabaseReadError(
            "DASHBOARD_PLAID_ENV is not supported."
        )

    client = get_supabase_user_client(access_token)
    try:
        response = (
            client.table("transactions")
            .select(
                "plaid_transaction_id,item_id,merchant,amount,"
                "transaction_date,category,custom_category,"
                "plaid_items!transactions_item_owner_fk!inner(environment)"
            )
            .eq("user_id", user_id)
            .eq("plaid_items.environment", DASHBOARD_PLAID_ENV)
            .eq("excluded_from_dashboard", False)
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
            transaction.get("plaid_transaction_id"),
            transaction.get("item_id"),
            transaction.get("merchant"),
            float(transaction["amount"]),
            transaction.get("transaction_date"),
            transaction.get("category"),
            transaction.get("custom_category"),
        )
        for transaction in response.data
    ]


def update_supabase_transaction_category(
    user_id,
    access_token,
    transaction_id,
    item_id,
    category,
):
    client = get_supabase_user_client(access_token)
    try:
        response = (
            client.table("transactions")
            .update({"custom_category": category})
            .eq("user_id", user_id)
            .eq("item_id", item_id)
            .eq("plaid_transaction_id", transaction_id)
            .select("id")
            .execute()
        )
    except (APIError, HttpxError, TimeoutError) as error:
        raise SupabaseWriteError(
            "Supabase transaction category update failed."
        ) from error
    return bool(response.data)


def reset_supabase_transaction_category(
    user_id,
    access_token,
    transaction_id,
    item_id,
):
    client = get_supabase_user_client(access_token)
    try:
        response = (
            client.table("transactions")
            .update({"custom_category": None})
            .eq("user_id", user_id)
            .eq("item_id", item_id)
            .eq("plaid_transaction_id", transaction_id)
            .select("id")
            .execute()
        )
    except (APIError, HttpxError, TimeoutError) as error:
        raise SupabaseWriteError(
            "Supabase transaction category reset failed."
        ) from error
    return bool(response.data)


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
