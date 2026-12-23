import re

from cryptography.fernet import Fernet, InvalidToken
from httpx import HTTPError as HttpxError
from postgrest.exceptions import APIError

from app.settings import (
    PLAID_ENV,
    PLAID_TOKEN_ENCRYPTION_KEY,
)
from app.supabase_client import get_supabase_client


_TOKEN_KEY_VERSION = 1
_SUPPORTED_ENVIRONMENTS = {"sandbox", "development", "production"}


class PlaidItemStoreError(Exception):
    pass


class PlaidItemStoreNotConfiguredError(PlaidItemStoreError):
    pass


class PlaidItemNotFoundError(PlaidItemStoreError):
    pass


class PlaidItemSelectionRequiredError(PlaidItemStoreError):
    pass


class PlaidItemTokenUnavailableError(PlaidItemStoreError):
    pass


def _get_fernet():
    if not PLAID_TOKEN_ENCRYPTION_KEY:
        raise PlaidItemStoreNotConfiguredError(
            "PLAID_TOKEN_ENCRYPTION_KEY is not configured."
        )

    try:
        return Fernet(PLAID_TOKEN_ENCRYPTION_KEY.encode("ascii"))
    except (UnicodeEncodeError, ValueError) as error:
        raise PlaidItemStoreNotConfiguredError(
            "PLAID_TOKEN_ENCRYPTION_KEY must be a valid Fernet key."
        ) from error


def _run_query(operation, query):
    try:
        return query.execute()
    except (APIError, HttpxError, TimeoutError) as error:
        raise PlaidItemStoreError(
            f"Plaid Item {operation} failed."
        ) from error


def store_plaid_item(
    user_id,
    plaid_item_id,
    access_token,
    environment=None,
    institution_id=None,
    institution_name=None,
    status="active",
):
    environment = PLAID_ENV if environment is None else environment
    if not user_id or not plaid_item_id or not access_token:
        raise PlaidItemStoreError(
            "Plaid Item ownership and credentials are required."
        )
    if environment not in _SUPPORTED_ENVIRONMENTS:
        raise PlaidItemStoreNotConfiguredError(
            "The Plaid Item environment must be sandbox, development, or production."
        )
    if status not in {"active", "duplicate_cleanup_required"}:
        raise PlaidItemStoreError("Unsupported Plaid Item status.")

    ciphertext = _get_fernet().encrypt(access_token.encode("utf-8")).decode("ascii")
    response = _run_query(
        "storage",
        get_supabase_client().rpc(
            "store_plaid_item_with_secret_v2",
            {
                "p_user_id": user_id,
                "p_plaid_item_id": plaid_item_id,
                "p_environment": environment,
                "p_access_token_ciphertext": ciphertext,
                "p_key_version": _TOKEN_KEY_VERSION,
                "p_institution_id": institution_id,
                "p_institution_name": institution_name,
                "p_status": status,
            },
        ),
    )
    item_id = response.data
    if isinstance(item_id, list) and len(item_id) == 1:
        item_id = item_id[0]
    if isinstance(item_id, dict):
        item_id = item_id.get("store_plaid_item_with_secret_v2")
    if not isinstance(item_id, str) or not item_id:
        raise PlaidItemStoreError(
            "Supabase did not return the stored Plaid Item ID."
        )

    return item_id


def list_plaid_items(user_id, environment=None):
    if environment is not None and environment not in _SUPPORTED_ENVIRONMENTS:
        raise PlaidItemStoreNotConfiguredError(
            "The Plaid Item environment must be sandbox, development, or production."
        )

    query = (
        get_supabase_client()
        .table("plaid_items")
        .select(
            "id,institution_id,institution_name,status,environment,"
            "sync_cursor,last_successful_sync_at,created_at"
        )
        .eq("user_id", user_id)
    )
    if environment is not None:
        query = query.eq("environment", environment)

    response = _run_query(
        "listing",
        query.order("created_at", desc=True),
    )
    items = response.data or []
    for item in items:
        account_response = _run_query(
            "accounts",
            get_supabase_client()
            .table("accounts")
            .select(
                "id,plaid_account_id,name,official_name,mask,type,subtype,is_active"
            )
            .eq("user_id", user_id)
            .eq("item_id", item["id"]),
        )
        accounts = account_response.data or []
        item["account_count"] = sum(
            bool(account.get("is_active")) for account in accounts
        )
        item["accounts"] = [
            {
                "id": account["id"],
                "plaid_account_id": account.get("plaid_account_id"),
                "name": account.get("name"),
                "official_name": account.get("official_name"),
                "mask": (
                    account["mask"]
                    if isinstance(account.get("mask"), str)
                    and re.fullmatch(r"[0-9]{4}", account["mask"])
                    else None
                ),
                "type": account.get("type"),
                "subtype": account.get("subtype"),
            }
            for account in accounts
            if account.get("is_active")
            or item.get("status") in {"disconnected", "archived_local_only"}
        ]
    return items


def plaid_item_has_secret(user_id, item_id):
    response = _run_query(
        "secret availability",
        get_supabase_client()
        .table("plaid_item_secrets")
        .select("item_id")
        .eq("user_id", user_id)
        .eq("item_id", item_id)
        .limit(1),
    )
    return bool(response.data)


def archive_plaid_item_without_secret(user_id, item_id):
    response = _run_query(
        "local archive",
        get_supabase_client().rpc(
            "archive_plaid_item_without_secret",
            {"p_user_id": user_id, "p_item_id": item_id},
        ),
    )
    if not isinstance(response.data, str) or response.data not in {
        "archived", "already_archived", "not_found", "token_present", "not_eligible"
    }:
        raise PlaidItemStoreError("Supabase returned an invalid local archive result.")
    return response.data


def get_plaid_item(user_id, item_id=None, allowed_statuses=("active",)):
    items = list_plaid_items(user_id)
    if item_id is not None:
        matches = [item for item in items if item.get("id") == item_id]
        if not matches:
            raise PlaidItemNotFoundError("Plaid Item was not found.")
        item = matches[0]
    else:
        eligible_items = [
            item for item in items if item.get("status") in allowed_statuses
        ]
        if len(eligible_items) > 1:
            raise PlaidItemSelectionRequiredError(
                "Select a Plaid Item when multiple Items are linked."
            )
        if not eligible_items:
            if items:
                raise PlaidItemTokenUnavailableError(
                    "The linked Plaid Item must be reconnected."
                )
            raise PlaidItemNotFoundError("No Plaid Item is linked.")
        item = eligible_items[0]

    if item.get("status") not in allowed_statuses:
        raise PlaidItemTokenUnavailableError(
            "The linked Plaid Item must be reconnected."
        )

    response = _run_query(
        "secret lookup",
        get_supabase_client()
        .table("plaid_item_secrets")
        .select("access_token_ciphertext,key_version")
        .eq("item_id", item["id"])
        .eq("user_id", user_id)
        .limit(1),
    )
    secret_rows = response.data or []
    if not secret_rows:
        raise PlaidItemTokenUnavailableError(
            "The linked Plaid Item must be reconnected."
        )

    secret = secret_rows[0]
    if secret.get("key_version") != _TOKEN_KEY_VERSION:
        raise PlaidItemStoreError(
            "The stored Plaid Item token uses an unsupported key version."
        )

    try:
        access_token = _get_fernet().decrypt(
            secret["access_token_ciphertext"].encode("ascii")
        ).decode("utf-8")
    except (InvalidToken, KeyError, UnicodeDecodeError, AttributeError) as error:
        raise PlaidItemStoreError(
            "The stored Plaid Item token could not be decrypted."
        ) from error

    return {
        **item,
        "access_token": access_token,
    }


def update_plaid_item_metadata(
    user_id,
    item_id,
    institution_id,
    institution_name,
):
    response = _run_query(
        "metadata update",
        get_supabase_client()
        .table("plaid_items")
        .update(
            {
                "institution_id": institution_id,
                "institution_name": institution_name,
            }
        )
        .eq("id", item_id)
        .eq("user_id", user_id)
        .select("id"),
    )
    if not response.data:
        raise PlaidItemNotFoundError("Plaid Item was not found.")


def update_plaid_item_sync_time(user_id, item_id, synced_at):
    response = _run_query(
        "sync time update",
        get_supabase_client()
        .table("plaid_items")
        .update(
            {
                "last_successful_sync_at": synced_at,
            }
        )
        .eq("id", item_id)
        .eq("user_id", user_id)
        .select("id"),
    )
    if not response.data:
        raise PlaidItemNotFoundError("Plaid Item was not found.")


def mark_plaid_item_reconnected(user_id, item_id):
    response = _run_query(
        "reconnect",
        get_supabase_client()
        .table("plaid_items")
        .update(
            {
                "status": "active",
            }
        )
        .eq("id", item_id)
        .eq("user_id", user_id)
        .eq("status", "reauth_required")
        .select("id"),
    )
    if not response.data:
        raise PlaidItemNotFoundError("Plaid Item was not found.")


def mark_plaid_item_reauth_required(user_id, item_id):
    response = _run_query(
        "reauthentication status update",
        get_supabase_client()
        .table("plaid_items")
        .update(
            {
                "status": "reauth_required",
            }
        )
        .eq("id", item_id)
        .eq("user_id", user_id)
        .eq("status", "active")
        .select("id"),
    )
    if not response.data:
        raise PlaidItemNotFoundError("Plaid Item was not found.")


def finalize_plaid_item_disconnect(user_id, item_id):
    response = _run_query(
        "disconnect",
        get_supabase_client().rpc(
            "finalize_plaid_item_disconnect",
            {
                "p_user_id": user_id,
                "p_item_id": item_id,
            },
        ),
    )
    if response.data is not True:
        raise PlaidItemNotFoundError("Plaid Item was not found.")
