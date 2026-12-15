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

    ciphertext = _get_fernet().encrypt(access_token.encode("utf-8")).decode("ascii")
    response = _run_query(
        "storage",
        get_supabase_client().rpc(
            "store_plaid_item_with_secret",
            {
                "p_user_id": user_id,
                "p_plaid_item_id": plaid_item_id,
                "p_environment": environment,
                "p_access_token_ciphertext": ciphertext,
                "p_key_version": _TOKEN_KEY_VERSION,
            },
        ),
    )
    item_id = response.data
    if isinstance(item_id, list) and len(item_id) == 1:
        item_id = item_id[0]
    if isinstance(item_id, dict):
        item_id = item_id.get("store_plaid_item_with_secret")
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
            "last_successful_sync_at,created_at"
        )
        .eq("user_id", user_id)
    )
    if environment is not None:
        query = query.eq("environment", environment)

    response = _run_query(
        "listing",
        query.order("created_at", desc=True),
    )
    return response.data or []


def get_plaid_item(user_id, item_id=None):
    items = list_plaid_items(user_id)
    if item_id is not None:
        matches = [item for item in items if item.get("id") == item_id]
        if not matches:
            raise PlaidItemNotFoundError("Plaid Item was not found.")
        item = matches[0]
    else:
        active_items = [item for item in items if item.get("status") == "active"]
        if len(active_items) > 1:
            raise PlaidItemSelectionRequiredError(
                "Select a Plaid Item when multiple Items are linked."
            )
        if not active_items:
            if items:
                raise PlaidItemTokenUnavailableError(
                    "The linked Plaid Item must be reconnected."
                )
            raise PlaidItemNotFoundError("No Plaid Item is linked.")
        item = active_items[0]

    if item.get("status") != "active":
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
