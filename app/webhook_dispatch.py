"""
Plaid Webhook Dispatch Module

Handles routing of verified Plaid webhook notifications to appropriate
background synchronization tasks.

This module bridges the webhook receiver (webhook_verification.py) with
the transaction synchronization system (plaid_sync.py).

Phase 2B Features:
- Identifies the Plaid Item associated with a webhook
- Retrieves the user who owns the Item
- Prepares background synchronization
- Preserves user overrides during sync
"""

import logging
from typing import Optional, Dict, Any, Tuple
from uuid import UUID

from plaid.exceptions import ApiException

from app.plaid_item_store import (
    PlaidItemNotFoundError,
    PlaidItemStoreError,
    list_plaid_items,
)
from app.supabase_client import (
    SupabaseNotConfiguredError,
    SupabaseReadError,
    get_supabase_client,
)


logger = logging.getLogger(__name__)


class WebhookDispatchError(Exception):
    """Base exception for webhook dispatch errors."""
    pass


class ItemNotFoundError(WebhookDispatchError):
    """Plaid Item could not be found."""
    pass


class UserNotFoundError(WebhookDispatchError):
    """User owning the Item could not be found."""
    pass


class SyncNotPreparedError(WebhookDispatchError):
    """Synchronization could not be prepared."""
    pass


def find_user_by_plaid_item(item_id: str, environment: str = "sandbox") -> Optional[str]:
    """
    Find the user_id that owns a Plaid Item.

    Args:
        item_id: The Plaid Item ID from the webhook
        environment: The Plaid environment (sandbox, development, production)

    Returns:
        The user_id as a string UUID, or None if not found

    Raises:
        SupabaseNotConfiguredError: Supabase is not configured
        SupabaseReadError: Database query failed
    """
    try:
        client = get_supabase_client()
    except SupabaseNotConfiguredError as e:
        logger.error("Supabase not configured for webhook dispatch", extra={"item_id": item_id})
        raise

    try:
        response = client.table("plaid_items").select("user_id").eq(
            "id", item_id
        ).eq(
            "environment", environment
        ).limit(1).execute()
    except Exception as e:
        logger.error(
            "Database query failed to find Plaid Item owner",
            extra={"item_id": item_id, "environment": environment, "error": str(e)}
        )
        raise SupabaseReadError(f"Failed to find Item owner: {e}") from e

    rows = response.data or []
    if not rows:
        logger.debug(
            "Plaid Item not found in database",
            extra={"item_id": item_id, "environment": environment}
        )
        return None

    user_id = rows[0].get("user_id")
    if not user_id:
        logger.warning(
            "Plaid Item has no associated user",
            extra={"item_id": item_id, "environment": environment}
        )
        return None

    logger.debug(
        "Found user for Plaid Item",
        extra={"item_id": item_id, "environment": environment, "user_id": user_id}
    )
    return user_id


def get_item_for_sync(
    user_id: str,
    item_id: str,
    environment: str = "sandbox",
) -> Dict[str, Any]:
    """
    Retrieve a Plaid Item with its access token for synchronization.

    Args:
        user_id: The user_id owning the Item
        item_id: The Plaid Item ID
        environment: The Plaid environment

    Returns:
        Dictionary with item data including access_token, sync_cursor, etc.

    Raises:
        PlaidItemNotFoundError: Item not found or not owned by user
        PlaidItemStoreError: Token retrieval failed
        UserNotFoundError: User does not own this item (implicit via PlaidItemNotFoundError)
    """
    try:
        items = list_plaid_items(user_id, environment=environment)
    except SupabaseNotConfiguredError as e:
        logger.error("Supabase not configured", extra={"user_id": user_id})
        raise PlaidItemStoreError("Supabase not configured") from e

    matching_items = [item for item in items if item.get("id") == item_id]
    if not matching_items:
        logger.warning(
            "Item not found for user",
            extra={"user_id": user_id, "item_id": item_id, "environment": environment}
        )
        raise PlaidItemNotFoundError(f"Item {item_id} not found for user {user_id}")

    item = matching_items[0]

    # Verify item is active or eligible for sync
    status = item.get("status")
    if status not in ("active", "reauth_required"):
        logger.warning(
            "Item not eligible for sync",
            extra={
                "user_id": user_id,
                "item_id": item_id,
                "status": status,
                "environment": environment
            }
        )
        raise PlaidItemStoreError(f"Item status '{status}' is not eligible for sync")

    # Get access token (this is expensive - requires Supabase secret lookup)
    try:
        client = get_supabase_client()
        response = client.table("plaid_item_secrets").select(
            "access_token_ciphertext,key_version"
        ).eq("item_id", item_id).eq("user_id", user_id).limit(1).execute()

        secret_rows = response.data or []
        if not secret_rows:
            logger.error(
                "Access token not found for Item",
                extra={"user_id": user_id, "item_id": item_id}
            )
            raise PlaidItemStoreError("Access token not found")

        secret = secret_rows[0]
        key_version = secret.get("key_version")

        # Decrypt token (implementation uses Fernet from plaid_item_store)
        from app.plaid_item_store import _get_fernet
        from cryptography.fernet import InvalidToken

        try:
            access_token = _get_fernet().decrypt(
                secret["access_token_ciphertext"].encode("ascii")
            ).decode("utf-8")
        except (InvalidToken, KeyError, UnicodeDecodeError, AttributeError) as e:
            logger.error(
                "Token decryption failed",
                extra={"user_id": user_id, "item_id": item_id, "error_type": type(e).__name__}
            )
            raise PlaidItemStoreError("Token decryption failed") from e

    except Exception as e:
        if isinstance(e, PlaidItemStoreError):
            raise
        logger.error(
            "Token retrieval failed",
            extra={"user_id": user_id, "item_id": item_id, "error": str(e)}
        )
        raise PlaidItemStoreError(f"Token retrieval failed: {e}") from e

    return {
        **item,
        "access_token": access_token,
    }


def dispatch_sync_updates_available(
    webhook_payload: Dict[str, Any],
    verified_environment: str = "sandbox",
) -> Dict[str, Any]:
    """
    Dispatch a SYNC_UPDATES_AVAILABLE webhook notification.

    This function:
    1. Validates the webhook environment matches the server configuration
    2. Extracts the item_id from the webhook
    3. Finds the user who owns the Item
    4. Retrieves the Item with access token
    5. Prepares (but does not execute) a background sync
    6. Returns metadata about the prepared sync

    Args:
        webhook_payload: The verified JWT payload from Plaid containing:
            - item_id: The Plaid Item ID
            - webhook_code: Should be "SYNC_UPDATES_AVAILABLE"
            - webhook_type: Should be "TRANSACTIONS"
            - environment: Plaid environment (sandbox, development, production)
            - timestamp: Webhook timestamp
            - new_transactions: Number of new transactions
        verified_environment: The trusted server Plaid environment (PLAID_ENV).
                             Used to validate webhook environment matches.

    Returns:
        Dictionary with dispatch metadata:
            - item_id: The Plaid Item ID
            - user_id: The user who owns the Item
            - webhook_code: Original webhook code
            - status: "prepared" or "skipped"
            - reason: Why it was skipped (if applicable)

    Raises:
        ItemNotFoundError: Item could not be found in the database
        UserNotFoundError: User owning the Item could not be found
        SyncNotPreparedError: Sync could not be prepared
        SupabaseReadError: Database query failed
    """
    # Extract metadata from webhook
    item_id = webhook_payload.get("item_id")
    webhook_code = webhook_payload.get("webhook_code")
    webhook_type = webhook_payload.get("webhook_type")
    payload_environment = webhook_payload.get("environment")
    timestamp = webhook_payload.get("timestamp")

    # Validate environment matches server configuration
    # Use verified_environment (from server config) for Item lookups
    # If payload specifies a different environment, reject the notification
    if payload_environment and payload_environment != verified_environment:
        logger.warning(
            "Webhook environment mismatch",
            extra={
                "payload_environment": payload_environment,
                "verified_environment": verified_environment,
                "item_id": item_id,
            }
        )
        return {
            "item_id": item_id,
            "user_id": None,
            "webhook_code": webhook_code,
            "status": "skipped",
            "reason": f"Webhook environment '{payload_environment}' does not match configured environment '{verified_environment}'",
        }

    # Use verified environment (from server config)
    environment = verified_environment

    if not item_id:
        logger.error(
            "Webhook missing item_id",
            extra={"webhook_code": webhook_code, "webhook_type": webhook_type}
        )
        raise SyncNotPreparedError("Webhook missing item_id")

    if webhook_code != "SYNC_UPDATES_AVAILABLE":
        logger.debug(
            "Webhook code not recognized for dispatch",
            extra={"webhook_code": webhook_code, "item_id": item_id}
        )
        return {
            "item_id": item_id,
            "user_id": None,
            "webhook_code": webhook_code,
            "status": "skipped",
            "reason": f"Webhook code '{webhook_code}' not handled in Phase 2B",
        }

    if webhook_type != "TRANSACTIONS":
        logger.debug(
            "Webhook type not recognized for dispatch",
            extra={"webhook_type": webhook_type, "item_id": item_id}
        )
        return {
            "item_id": item_id,
            "user_id": None,
            "webhook_code": webhook_code,
            "status": "skipped",
            "reason": f"Webhook type '{webhook_type}' not handled",
        }

    # Find the user who owns this Item
    try:
        user_id = find_user_by_plaid_item(item_id, environment)
    except SupabaseReadError as e:
        logger.error(
            "Failed to find Item owner",
            extra={"item_id": item_id, "environment": environment}
        )
        raise ItemNotFoundError(f"Could not find owner of Item {item_id}") from e

    if not user_id:
        logger.warning(
            "Item owner not found",
            extra={"item_id": item_id, "environment": environment}
        )
        raise UserNotFoundError(f"No user found for Item {item_id}")

    # Retrieve the Item with access token
    try:
        item = get_item_for_sync(user_id, item_id, environment)
    except PlaidItemNotFoundError as e:
        logger.warning(
            "Item not found for sync",
            extra={"user_id": user_id, "item_id": item_id}
        )
        raise ItemNotFoundError(str(e)) from e
    except PlaidItemStoreError as e:
        logger.error(
            "Item retrieval failed",
            extra={"user_id": user_id, "item_id": item_id, "error": str(e)}
        )
        raise SyncNotPreparedError(f"Could not retrieve Item: {e}") from e

    # In Phase 2B, we prepare but don't execute the sync
    # Future versions will queue this for background processing
    logger.info(
        "Webhook dispatch prepared for sync",
        extra={
            "user_id": user_id,
            "item_id": item_id,
            "environment": environment,
            "new_transactions": webhook_payload.get("new_transactions"),
            "webhook_timestamp": timestamp,
        }
    )

    return {
        "item_id": item_id,
        "user_id": user_id,
        "webhook_code": webhook_code,
        "status": "prepared",
        "environment": environment,
        "new_transactions": webhook_payload.get("new_transactions"),
    }
