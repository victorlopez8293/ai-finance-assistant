"""
Plaid Webhook Sync Coordinator

Handles background synchronization of transactions after receiving
verified SYNC_UPDATES_AVAILABLE webhooks.

This module bridges webhook receipt (webhook_verification.py) with
transaction synchronization (plaid_sync.py).

IMPORTANT LIMITATIONS (Phase 2C):
- Uses FastAPI BackgroundTasks (in-process, not durable)
- Locks are in-memory only (not safe for multiple workers)
- In-process tasks are lost if app crashes/restarts
- Phase 2D will add durable queue (Redis/RQ) for production
"""

import logging
from typing import Optional, Dict, Any
from uuid import UUID
import asyncio

from plaid.exceptions import ApiException

from app.webhook_dispatch import (
    get_item_for_sync,
    UserNotFoundError,
    ItemNotFoundError,
    SyncNotPreparedError,
)
from app.supabase_client import (
    SupabaseNotConfiguredError,
    SupabaseReadError,
    SupabaseWriteError,
)
from app.plaid_sync import InvalidSyncPageError
from app.supabase_sync_recovery import (
    find_pending_supabase_recovery,
    apply_supabase_recovery,
    prepare_supabase_recovery,
)
from app.dashboard_repository import DashboardReadError
from app.auth import AuthenticatedUser


logger = logging.getLogger(__name__)


class WebhookSyncCoordinatorError(Exception):
    """Base exception for sync coordinator errors."""
    pass


class BackgroundSyncUnavailableError(WebhookSyncCoordinatorError):
    """Background sync infrastructure not available."""
    pass


# In-process lock for preventing overlapping syncs per Item
# IMPORTANT: This is NOT durable across workers or restarts (Phase 2C limitation)
_sync_locks: Dict[str, asyncio.Lock] = {}


def _get_sync_lock(item_id: str) -> asyncio.Lock:
    """
    Get or create an async lock for an Item.
    
    IMPORTANT: This lock is in-process only and not safe for:
    - Multiple FastAPI workers
    - Server restarts
    - Multiple machines
    
    Phase 2D will use Redis-based distributed locks.
    """
    if item_id not in _sync_locks:
        _sync_locks[item_id] = asyncio.Lock()
    return _sync_locks[item_id]


async def execute_background_sync(
    user_id: str,
    item_id: str,
    environment: str = "sandbox",
    webhook_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Execute transaction synchronization in background after webhook receipt.
    
    This async function is scheduled by BackgroundTasks after successful
    webhook verification and Item validation.
    
    IMPORTANT BEHAVIOR:
    - Acquires in-process lock for the Item (prevents overlapping syncs)
    - Retrieves and decrypts access token (only at execution time)
    - Fetches transaction updates from Plaid
    - Applies updates to Supabase (preserves user overrides)
    - Logs all activity and errors (does NOT raise exceptions)
    - Updates sync cursor on success
    - Preserves cursor on failure (no duplicate transactions)
    
    Args:
        user_id: The user ID owning the Item (trusted from webhook dispatch)
        item_id: The Plaid Item ID (trusted from webhook dispatch)
        environment: Plaid environment (trusted from webhook dispatch)
        webhook_payload: Original webhook payload for logging context
    
    Returns:
        Dictionary with sync result:
        {
            "status": "success" | "failed" | "conflict" | "already_syncing",
            "item_id": item_id,
            "user_id": user_id,
            "imported_count": Optional[int],
            "error": Optional[str],
            "reason": Optional[str],
            "cursor_preserved": bool,  # Whether cursor was preserved on failure
        }
    
    Raises:
        BackgroundSyncUnavailableError: Sync infrastructure unavailable
    
    NOTE: This function does NOT raise exceptions for Plaid or Supabase errors.
    All failures are logged and returned in the status dictionary.
    The webhook endpoint does not wait for this to complete.
    """
    # Acquire in-process lock for this Item (prevents overlapping syncs)
    # IMPORTANT: This is NOT durable for multiple workers (Phase 2C limitation)
    lock = _get_sync_lock(item_id)
    
    try:
        # Use timeout to prevent indefinite waiting
        # If another sync is taking too long, log and skip this one
        acquired = await asyncio.wait_for(lock.acquire(), timeout=1.0)
        if not acquired:
            logger.warning(
                "Could not acquire sync lock (timeout)",
                extra={"user_id": user_id, "item_id": item_id}
            )
            return {
                "status": "already_syncing",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": "Another sync is in progress",
                "reason": "Timeout acquiring lock",
                "cursor_preserved": True,
            }
    except asyncio.TimeoutError:
        logger.warning(
            "Sync lock timeout",
            extra={"user_id": user_id, "item_id": item_id}
        )
        return {
            "status": "already_syncing",
            "item_id": item_id,
            "user_id": user_id,
            "imported_count": None,
            "error": "Another sync is in progress",
            "reason": "Lock acquisition timeout",
            "cursor_preserved": True,
        }
    
    try:
        # Retrieve Item with access token (expensive operation, only done at execution)
        try:
            item = get_item_for_sync(user_id, item_id, environment)
        except (UserNotFoundError, ItemNotFoundError) as e:
            logger.warning(
                "Sync skipped: Item or user not found",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "error": str(e),
                }
            )
            return {
                "status": "failed",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": str(e),
                "reason": "Item or user not found",
                "cursor_preserved": True,
            }
        except SyncNotPreparedError as e:
            logger.warning(
                "Sync skipped: Sync not prepared",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "error": str(e),
                }
            )
            return {
                "status": "failed",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": str(e),
                "reason": "Token unavailable",
                "cursor_preserved": True,
            }
        
        # Retrieve access token
        access_token = item.get("access_token")
        if not access_token:
            logger.error(
                "Sync failed: Access token missing",
                extra={"user_id": user_id, "item_id": item_id}
            )
            return {
                "status": "failed",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": "Access token unavailable",
                "reason": "Token retrieval failed",
                "cursor_preserved": True,
            }
        
        # Call the existing sync logic (simple_transactions rewritten for background use)
        # This reuses existing transaction sync, cursor management, and override preservation
        sync_result = await _execute_sync_batch(
            user_id=user_id,
            item_id=item_id,
            access_token=access_token,
            environment=environment,
            sync_cursor=item.get("sync_cursor"),
            webhook_payload=webhook_payload,
        )
        
        return sync_result
        
    except BackgroundSyncUnavailableError as e:
        logger.error(
            "Sync failed: Infrastructure unavailable",
            extra={
                "user_id": user_id,
                "item_id": item_id,
                "error": str(e),
            }
        )
        return {
            "status": "failed",
            "item_id": item_id,
            "user_id": user_id,
            "imported_count": None,
            "error": str(e),
            "reason": "Infrastructure unavailable",
            "cursor_preserved": True,
        }
    except Exception as e:
        # Catch all other exceptions to prevent background task from crashing
        logger.error(
            "Sync failed: Unexpected error",
            extra={
                "user_id": user_id,
                "item_id": item_id,
                "error": str(e),
                "error_type": type(e).__name__,
            }
        )
        return {
            "status": "failed",
            "item_id": item_id,
            "user_id": user_id,
            "imported_count": None,
            "error": f"Unexpected error: {type(e).__name__}",
            "reason": "Internal error",
            "cursor_preserved": True,
        }
    finally:
        # Release the lock
        if lock.locked():
            lock.release()


async def _execute_sync_batch(
    user_id: str,
    item_id: str,
    access_token: str,
    environment: str,
    sync_cursor: Optional[str],
    webhook_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Execute the actual transaction sync batch.
    
    This function:
    1. Collects transaction updates from Plaid
    2. Recovers any pending batches (interrupted syncs)
    3. Applies the batch to Supabase
    4. Updates the sync cursor
    5. Preserves all user overrides
    
    Args:
        user_id: User ID (for logging and validation)
        item_id: Plaid Item ID
        access_token: Decrypted Plaid access token
        environment: Plaid environment
        sync_cursor: Previous sync cursor (for pagination)
        webhook_payload: Original webhook for logging
    
    Returns:
        Sync result dictionary with status and counts
    """
    # Import here to avoid circular imports
    from app.plaid_sync import collect_transaction_updates
    from app.plaid_client import get_transactions
    
    try:
        # Step 1: Recover pending batch if sync was interrupted
        try:
            # Create a synthetic AuthenticatedUser for recovery lookup
            # We don't use this for auth; only for database context
            synthetic_user = type('obj', (object,), {'user_id': user_id})()
            
            pending_batch_id = find_pending_supabase_recovery(
                synthetic_user,
                item_id,
                environment,
            )
            
            if pending_batch_id:
                logger.info(
                    "Recovering pending sync batch",
                    extra={
                        "user_id": user_id,
                        "item_id": item_id,
                        "batch_id": pending_batch_id,
                    }
                )
                # Apply the pending batch (this completes the interrupted sync)
                apply_supabase_recovery(
                    synthetic_user,
                    item_id,
                    environment,
                    pending_batch_id,
                )
                logger.info(
                    "Pending sync batch recovered",
                    extra={
                        "user_id": user_id,
                        "item_id": item_id,
                        "batch_id": pending_batch_id,
                    }
                )
        except (SupabaseReadError, SupabaseWriteError, DashboardReadError) as e:
            logger.warning(
                "Could not recover pending batch",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "error": str(e),
                }
            )
            # Continue with fresh sync; don't fail
        
        # Step 2: Collect transaction updates from Plaid
        try:
            logger.info(
                "Collecting transaction updates",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "has_cursor": sync_cursor is not None,
                }
            )
            
            data = collect_transaction_updates(
                get_transactions,
                access_token,
                environment,
                sync_cursor,
            )
            
            logger.info(
                "Transaction updates collected",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "added": len(data.get("added", [])),
                    "modified": len(data.get("modified", [])),
                    "removed": len(data.get("removed", [])),
                }
            )
        except ApiException as error:
            # Handle Plaid-specific errors
            import json
            try:
                plaid_error = json.loads(error.body or b"{}")
            except (json.JSONDecodeError, TypeError):
                plaid_error = {}
            
            error_code = plaid_error.get("error_code")
            
            if error_code == "ITEM_LOGIN_REQUIRED":
                logger.warning(
                    "Item requires re-authentication",
                    extra={
                        "user_id": user_id,
                        "item_id": item_id,
                        "error_code": error_code,
                    }
                )
                # Mark item as reauth_required (Phase 2D will handle)
                return {
                    "status": "failed",
                    "item_id": item_id,
                    "user_id": user_id,
                    "imported_count": None,
                    "error": "Item requires re-authentication",
                    "reason": error_code,
                    "cursor_preserved": True,
                }
            
            logger.error(
                "Plaid API error during sync",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "error_code": error_code,
                }
            )
            return {
                "status": "failed",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": f"Plaid API error: {error_code}",
                "reason": "Plaid error",
                "cursor_preserved": True,
            }
        except InvalidSyncPageError as error:
            logger.error(
                "Invalid sync page from Plaid",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "error": str(error),
                }
            )
            return {
                "status": "failed",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": "Invalid transaction data from Plaid",
                "reason": "Data validation error",
                "cursor_preserved": True,
            }
        
        # Step 3: Check if there are any updates to apply
        if not data.get("next_cursor") and not any(
            data.get(kind) for kind in ("added", "modified", "removed")
        ):
            logger.info(
                "No transactions to sync",
                extra={"user_id": user_id, "item_id": item_id}
            )
            return {
                "status": "success",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": 0,
                "error": None,
                "reason": "No updates available",
                "cursor_preserved": True,
            }
        
        # Step 4: Prepare sync batch for Supabase
        try:
            from uuid import uuid4
            
            synthetic_user = type('obj', (object,), {'user_id': user_id})()
            batch_id = str(uuid4())
            
            logger.info(
                "Preparing sync batch",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "batch_id": batch_id,
                }
            )
            
            # Prepare the recovery (stages the batch without committing)
            state = prepare_supabase_recovery(
                synthetic_user,
                item_id,
                environment,
                batch_id,
                sync_cursor,
                data,
            )
            
            if state != "prepared":
                logger.error(
                    "Sync batch preparation failed",
                    extra={
                        "user_id": user_id,
                        "item_id": item_id,
                        "batch_id": batch_id,
                        "state": state,
                    }
                )
                return {
                    "status": "failed",
                    "item_id": item_id,
                    "user_id": user_id,
                    "imported_count": None,
                    "error": f"Batch preparation failed: {state}",
                    "reason": "Preparation error",
                    "cursor_preserved": True,
                }
            
            # Step 5: Apply the batch to Supabase (this commits the sync)
            logger.info(
                "Applying sync batch",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "batch_id": batch_id,
                }
            )
            
            apply_supabase_recovery(
                synthetic_user,
                item_id,
                environment,
                batch_id,
            )
            
            # Success! Count imported transactions
            imported_count = len(data.get("added", []))
            
            logger.info(
                "Sync batch applied successfully",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "batch_id": batch_id,
                    "imported_count": imported_count,
                }
            )
            
            return {
                "status": "success",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": imported_count,
                "error": None,
                "reason": "Sync completed successfully",
                "cursor_preserved": True,
            }
            
        except (SupabaseNotConfiguredError, SupabaseWriteError, SupabaseReadError) as error:
            logger.error(
                "Supabase error during batch application",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "error": str(error),
                    "error_type": type(error).__name__,
                }
            )
            return {
                "status": "failed",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": f"Database error: {type(error).__name__}",
                "reason": "Supabase operation failed",
                "cursor_preserved": True,
            }
        except Exception as error:
            logger.error(
                "Unexpected error during batch application",
                extra={
                    "user_id": user_id,
                    "item_id": item_id,
                    "error": str(error),
                    "error_type": type(error).__name__,
                }
            )
            return {
                "status": "failed",
                "item_id": item_id,
                "user_id": user_id,
                "imported_count": None,
                "error": f"Unexpected error: {type(error).__name__}",
                "reason": "Internal error",
                "cursor_preserved": True,
            }
            
    except BackgroundSyncUnavailableError:
        raise  # Re-raise infrastructure errors
    except Exception as e:
        # Catch any other exceptions to prevent task crash
        logger.error(
            "Unexpected error in sync batch execution",
            extra={
                "user_id": user_id,
                "item_id": item_id,
                "error": str(e),
                "error_type": type(e).__name__,
            }
        )
        raise BackgroundSyncUnavailableError(f"Sync batch execution failed: {e}") from e
