from datetime import date
from functools import lru_cache
from httpx import HTTPError as HttpxError
from postgrest.exceptions import APIError
from uuid import UUID, uuid4

from app.settings import (
    DASHBOARD_PLAID_ENV,
    PLAID_SYNC_REVISIONS_ENABLED,
    PLAID_SYNC_TOMBSTONES_ENABLED,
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


class SupabaseCategoryConflictError(SupabaseWriteError):
    pass


class SupabaseFlowConflictError(SupabaseWriteError):
    pass


class SupabaseFlowValidationError(SupabaseWriteError):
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
    if PLAID_SYNC_REVISIONS_ENABLED:
        raise SupabaseWriteError("Legacy transaction writes are disabled in revision mode.")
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


def normalize_transaction_batch(batch):
    def clean_scalar(value):
        if not isinstance(value, str):
            return None
        cleaned = value.strip()
        return cleaned or None

    def clean_object(value):
        return value if isinstance(value, dict) else {}

    def transaction_metadata(transaction):
        payment_meta = clean_object(transaction.get("payment_meta"))
        category = clean_object(transaction.get("personal_finance_category"))
        counterparties = []
        raw_counterparties = transaction.get("counterparties")
        if isinstance(raw_counterparties, list):
            for counterparty in raw_counterparties:
                if not isinstance(counterparty, dict):
                    continue
                projected = {
                    "name": clean_scalar(counterparty.get("name")),
                    "entity_id": clean_scalar(counterparty.get("entity_id")),
                    "confidence_level": clean_scalar(
                        counterparty.get("confidence_level")
                    ),
                }
                if any(value is not None for value in projected.values()):
                    counterparties.append(projected)

        metadata = {
            "name": clean_scalar(transaction.get("name")),
            "original_description": clean_scalar(
                transaction.get("original_description")
            ),
            "payment_channel": clean_scalar(transaction.get("payment_channel")),
            "merchant_entity_id": clean_scalar(
                transaction.get("merchant_entity_id")
            ),
            "payment_meta": {
                "payee": clean_scalar(payment_meta.get("payee")),
                "payer": clean_scalar(payment_meta.get("payer")),
                "payment_method": clean_scalar(
                    payment_meta.get("payment_method")
                ),
            },
            "counterparties": counterparties,
            "personal_finance_category": {
                "detailed": clean_scalar(category.get("detailed")),
                "confidence_level": clean_scalar(
                    category.get("confidence_level")
                ),
            },
        }
        if not (
            any(
                metadata[field] is not None
                for field in (
                    "name",
                    "original_description",
                    "payment_channel",
                    "merchant_entity_id",
                )
            )
            or any(value is not None for value in metadata["payment_meta"].values())
            or counterparties
            or any(
                value is not None
                for value in metadata["personal_finance_category"].values()
            )
        ):
            return None
        return metadata

    def transaction_payload(transaction):
        payload = {
            field: transaction[field]
            for field in ("transaction_id", "account_id", "amount", "date", "pending")
        }
        if isinstance(payload["date"], date):
            payload["date"] = payload["date"].isoformat()
        for field in ("merchant_name", "iso_currency_code", "pending_transaction_id"):
            if field in transaction:
                payload[field] = transaction[field]
        category = clean_object(transaction.get("personal_finance_category"))
        if category:
            payload["personal_finance_category"] = {"primary": category.get("primary")}
        metadata = transaction_metadata(transaction)
        if metadata is not None:
            payload["plaid_metadata"] = metadata
        return payload

    return {
        "next_cursor": batch["next_cursor"],
        "added": [transaction_payload(row) for row in batch["added"]],
        "modified": [transaction_payload(row) for row in batch["modified"]],
        "removed": [{"transaction_id": row["transaction_id"]} for row in batch["removed"]],
    }


def apply_supabase_transaction_batch(
    batch_id,
    user_id,
    item_id,
    environment,
    expected_cursor,
    batch,
):
    normalized = normalize_transaction_batch(batch)
    response = _execute(
        get_supabase_client().rpc(
            "apply_plaid_sync_batch",
            {
                "p_batch_id": batch_id,
                "p_user_id": user_id,
                "p_item_id": item_id,
                "p_environment": environment,
                "p_expected_cursor": expected_cursor,
                "p_next_cursor": normalized["next_cursor"],
                "p_added": normalized["added"],
                "p_modified": normalized["modified"],
                "p_removed": normalized["removed"],
            },
        ),
        "transaction batch",
    )
    if response.data != "applied":
        raise SupabaseWriteError("Supabase returned an invalid transaction batch result.")


def get_sqlite_replica_snapshot(user_id, environment):
    response = _execute(
        get_supabase_client().rpc("get_sqlite_replica_snapshot", {
            "p_user_id": user_id, "p_environment": environment,
        }),
        "SQLite replica snapshot",
    )
    return response.data


def get_transaction_scope_revision(user_id, environment):
    response = _execute(
        get_supabase_client().rpc("get_transaction_scope_revision", {
            "p_user_id": user_id, "p_environment": environment,
        }),
        "transaction scope revision",
    )
    revision = response.data
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise SupabaseWriteError("Supabase returned an invalid transaction scope revision.")
    return revision


def compare_and_set_supabase_category(
    access_token, operation_id, item_id, environment, transaction_id,
    expected_revision, category,
):
    try:
        response = _execute(
            get_supabase_user_client(access_token).rpc(
                "compare_and_set_transaction_category",
                {
                    "p_operation_id": operation_id,
                    "p_item_id": item_id,
                    "p_environment": environment,
                    "p_transaction_id": transaction_id,
                    "p_expected_revision": expected_revision,
                    "p_category": category,
                },
            ),
            "revision-checked category edit",
        )
    except SupabaseWriteError as error:
        if isinstance(error.__cause__, APIError) and error.__cause__.code == "40001":
            raise SupabaseCategoryConflictError("The category has changed.") from error
        raise
    result = response.data
    revision = result.get("category_revision") if isinstance(result, dict) else None
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise SupabaseWriteError("Supabase returned an invalid category edit receipt.")
    return revision


def compare_and_set_supabase_flow(
    access_token, operation_id, item_id, environment, transaction_id,
    expected_revision, flow_type,
):
    try:
        response = _execute(
            get_supabase_user_client(access_token).rpc(
                "compare_and_set_transaction_flow",
                {
                    "p_operation_id": operation_id,
                    "p_item_id": item_id,
                    "p_environment": environment,
                    "p_transaction_id": transaction_id,
                    "p_expected_revision": expected_revision,
                    "p_flow_type": flow_type,
                },
            ),
            "revision-checked flow edit",
        )
    except SupabaseWriteError as error:
        if isinstance(error.__cause__, APIError) and error.__cause__.code == "40001":
            raise SupabaseFlowConflictError("The transaction flow has changed.") from error
        if isinstance(error.__cause__, APIError) and error.__cause__.code == "P0001":
            raise SupabaseFlowValidationError(
                "The financial-flow correction is not valid for this transaction."
            ) from error
        raise
    result = response.data
    revision = result.get("category_revision") if isinstance(result, dict) else None
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise SupabaseWriteError("Supabase returned an invalid flow edit receipt.")
    return revision


def get_supabase_recent_transactions(user_id, access_token):
    if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
        raise SupabaseReadError(
            "DASHBOARD_PLAID_ENV is not supported."
        )

    client = get_supabase_user_client(access_token)
    try:
        query = (
            client.table("transactions")
            .select(
                "plaid_transaction_id,item_id,merchant,amount,"
                "transaction_date,category,custom_category,custom_flow_type,"
                + ("category_revision," if PLAID_SYNC_REVISIONS_ENABLED else "")
                + "plaid_items!transactions_item_owner_fk!inner(environment)"
            )
            .eq("user_id", user_id)
            .eq("plaid_items.environment", DASHBOARD_PLAID_ENV)
            .eq("excluded_from_dashboard", False)
        )
        if PLAID_SYNC_TOMBSTONES_ENABLED:
            query = query.eq("plaid_removed", False)
        response = query.order("transaction_date", desc=True).limit(10).execute()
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
            transaction.get("custom_flow_type"),
        ) + ((transaction.get("category_revision"),) if PLAID_SYNC_REVISIONS_ENABLED else ())
        for transaction in response.data
    ]


def _dashboard_item_visible(client, user_id, item_id):
    if DASHBOARD_PLAID_ENV not in {"sandbox", "development", "production"}:
        raise SupabaseWriteError("The dashboard environment is not supported.")
    response = (
        client.table("plaid_items")
        .select("id")
        .eq("user_id", user_id)
        .eq("id", item_id)
        .eq("environment", DASHBOARD_PLAID_ENV)
        .limit(1)
        .execute()
    )
    return bool(response.data)


def _legacy_category_after_revision_migration(
    client, user_id, access_token, transaction_id, item_id, category
):
    item_response = _execute(
        client.table("plaid_items").select("environment")
        .eq("user_id", user_id).eq("id", item_id).limit(1),
        "category Item lookup",
    )
    if not item_response.data:
        return False
    environment = item_response.data[0].get("environment")
    if environment not in {"sandbox", "development", "production"}:
        raise SupabaseWriteError("The category Item environment is invalid.")
    if PLAID_SYNC_TOMBSTONES_ENABLED and environment != DASHBOARD_PLAID_ENV:
        return False
    for _ in range(3):
        response = _execute(
            client.table("transactions").select("category_revision")
            .eq("user_id", user_id).eq("item_id", item_id)
            .eq("plaid_transaction_id", transaction_id).eq("plaid_removed", False).limit(1),
            "category revision lookup",
        )
        if not response.data:
            return False
        revision = response.data[0].get("category_revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise SupabaseWriteError("The category revision is invalid.")
        try:
            compare_and_set_supabase_category(
                access_token, str(uuid4()), item_id, environment,
                transaction_id, revision, category,
            )
            return True
        except SupabaseCategoryConflictError:
            continue
    raise SupabaseCategoryConflictError("The category changed repeatedly.")


def update_supabase_transaction_category(
    user_id,
    access_token,
    transaction_id,
    item_id,
    category,
):
    if PLAID_SYNC_REVISIONS_ENABLED:
        raise SupabaseWriteError("Category edits require the revision-checked writer.")
    client = get_supabase_user_client(access_token)
    try:
        if PLAID_SYNC_TOMBSTONES_ENABLED and not _dashboard_item_visible(
            client, user_id, item_id
        ):
            return False
        query = (
            client.table("transactions")
            .update({"custom_category": category})
            .eq("user_id", user_id)
            .eq("item_id", item_id)
            .eq("plaid_transaction_id", transaction_id)
        )
        if PLAID_SYNC_TOMBSTONES_ENABLED:
            query = query.eq("plaid_removed", False)
        response = query.select("id").execute()
    except APIError as error:
        if error.code == "42501":
            return _legacy_category_after_revision_migration(
                client, user_id, access_token, transaction_id, item_id, category
            )
        raise SupabaseWriteError(
            "Supabase transaction category update failed."
        ) from error
    except (HttpxError, TimeoutError) as error:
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
    if PLAID_SYNC_REVISIONS_ENABLED:
        raise SupabaseWriteError("Category edits require the revision-checked writer.")
    client = get_supabase_user_client(access_token)
    try:
        if PLAID_SYNC_TOMBSTONES_ENABLED and not _dashboard_item_visible(
            client, user_id, item_id
        ):
            return False
        query = (
            client.table("transactions")
            .update({"custom_category": None})
            .eq("user_id", user_id)
            .eq("item_id", item_id)
            .eq("plaid_transaction_id", transaction_id)
        )
        if PLAID_SYNC_TOMBSTONES_ENABLED:
            query = query.eq("plaid_removed", False)
        response = query.select("id").execute()
    except APIError as error:
        if error.code == "42501":
            return _legacy_category_after_revision_migration(
                client, user_id, access_token, transaction_id, item_id, None
            )
        raise SupabaseWriteError(
            "Supabase transaction category reset failed."
        ) from error
    except (HttpxError, TimeoutError) as error:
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
