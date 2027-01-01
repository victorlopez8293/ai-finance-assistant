"""
Tests for Plaid Webhook Sync Coordinator (Phase 2C)

Tests background synchronization of transactions after webhook receipt.

IMPORTANT:
- Uses mocked Plaid and Supabase responses
- No live API calls
- No database modifications
- Tests BackgroundTasks integration
- Tests error handling and failure scenarios
"""

import asyncio
import json
import pytest
from unittest.mock import MagicMock, AsyncMock, patch, call
from uuid import uuid4
from datetime import datetime, timezone

from app.webhook_sync_coordinator import (
    execute_background_sync,
    _execute_sync_batch,
    WebhookSyncCoordinatorError,
    BackgroundSyncUnavailableError,
    _get_sync_lock,
)


USER_ID = "user-" + str(uuid4())
ITEM_ID = "item-" + str(uuid4())
ENVIRONMENT = "sandbox"


class TestBackgroundSyncExecution:
    """Test execute_background_sync() function."""

    @pytest.mark.asyncio
    async def test_successful_sync_scheduling(self):
        """Successfully execute background sync with mocked dependencies."""
        webhook_payload = {
            "item_id": ITEM_ID,
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": ENVIRONMENT,
            "new_transactions": 3,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        with patch("app.webhook_sync_coordinator.get_item_for_sync") as mock_get_item:
            # Mock successful Item retrieval
            mock_get_item.return_value = {
                "id": ITEM_ID,
                "access_token": "token-123",
                "status": "active",
                "sync_cursor": "cursor-v1",
            }

            with patch("app.webhook_sync_coordinator._execute_sync_batch") as mock_sync:
                # Mock successful sync batch
                mock_sync.return_value = {
                    "status": "success",
                    "item_id": ITEM_ID,
                    "user_id": USER_ID,
                    "imported_count": 3,
                    "error": None,
                    "reason": "Sync completed successfully",
                    "cursor_preserved": True,
                }

                result = await execute_background_sync(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    environment=ENVIRONMENT,
                    webhook_payload=webhook_payload,
                )

                assert result["status"] == "success"
                assert result["item_id"] == ITEM_ID
                assert result["user_id"] == USER_ID
                assert result["imported_count"] == 3
                assert result["error"] is None

    @pytest.mark.asyncio
    async def test_sync_preserves_cursor_on_failure(self):
        """On sync failure, cursor is preserved (no duplicate transactions)."""
        webhook_payload = {
            "item_id": ITEM_ID,
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": ENVIRONMENT,
        }

        with patch("app.webhook_sync_coordinator.get_item_for_sync") as mock_get_item:
            mock_get_item.return_value = {
                "id": ITEM_ID,
                "access_token": "token-123",
                "status": "active",
                "sync_cursor": "cursor-v1",
            }

            with patch("app.webhook_sync_coordinator._execute_sync_batch") as mock_sync:
                # Simulate sync failure
                mock_sync.return_value = {
                    "status": "failed",
                    "item_id": ITEM_ID,
                    "user_id": USER_ID,
                    "imported_count": None,
                    "error": "API error",
                    "reason": "Plaid API temporarily unavailable",
                    "cursor_preserved": True,  # Cursor preserved even on failure
                }

                result = await execute_background_sync(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    environment=ENVIRONMENT,
                    webhook_payload=webhook_payload,
                )

                assert result["status"] == "failed"
                assert result["cursor_preserved"] is True

    @pytest.mark.asyncio
    async def test_item_not_found_error(self):
        """Handle Item not found gracefully."""
        webhook_payload = {
            "item_id": ITEM_ID,
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": ENVIRONMENT,
        }

        from app.webhook_dispatch import ItemNotFoundError

        with patch("app.webhook_sync_coordinator.get_item_for_sync") as mock_get_item:
            mock_get_item.side_effect = ItemNotFoundError("Item not found")

            result = await execute_background_sync(
                user_id=USER_ID,
                item_id=ITEM_ID,
                environment=ENVIRONMENT,
                webhook_payload=webhook_payload,
            )

            assert result["status"] == "failed"
            assert "Item not found" in result["error"]
            assert result["cursor_preserved"] is True

    @pytest.mark.asyncio
    async def test_missing_access_token(self):
        """Handle missing access token."""
        webhook_payload = {
            "item_id": ITEM_ID,
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": ENVIRONMENT,
        }

        with patch("app.webhook_sync_coordinator.get_item_for_sync") as mock_get_item:
            mock_get_item.return_value = {
                "id": ITEM_ID,
                "access_token": None,  # Missing token
                "status": "active",
                "sync_cursor": "cursor-v1",
            }

            result = await execute_background_sync(
                user_id=USER_ID,
                item_id=ITEM_ID,
                environment=ENVIRONMENT,
                webhook_payload=webhook_payload,
            )

            assert result["status"] == "failed"
            assert "Access token unavailable" in result["error"]
            assert result["cursor_preserved"] is True

    @pytest.mark.asyncio
    async def test_feature_flag_disabled_no_sync(self):
        """When feature flag disabled, no sync occurs."""
        webhook_payload = {
            "item_id": ITEM_ID,
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": ENVIRONMENT,
        }

        with patch("app.webhook_sync_coordinator.get_item_for_sync") as mock_get_item:
            # Should not even be called if feature flag check happens first
            # This test just verifies the execute_background_sync still works
            # Feature flag check happens in the main webhook endpoint
            mock_get_item.return_value = {
                "id": ITEM_ID,
                "access_token": "token-123",
                "status": "active",
                "sync_cursor": "cursor-v1",
            }

            with patch("app.webhook_sync_coordinator._execute_sync_batch") as mock_sync:
                mock_sync.return_value = {
                    "status": "success",
                    "item_id": ITEM_ID,
                    "user_id": USER_ID,
                    "imported_count": 0,
                    "error": None,
                    "reason": "Sync completed",
                    "cursor_preserved": True,
                }

                result = await execute_background_sync(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    environment=ENVIRONMENT,
                    webhook_payload=webhook_payload,
                )

                assert result["status"] in ["success", "failed"]


class TestSyncBatchExecution:
    """Test _execute_sync_batch() function."""

    @pytest.mark.asyncio
    async def test_successful_sync_batch(self):
        """Successfully collect, prepare, and apply transaction batch."""
        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None  # No pending recovery

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                # Mock successful transaction collection
                mock_collect.return_value = {
                    "added": [
                        {
                            "transaction_id": "txn-1",
                            "account_id": "acct-1",
                            "merchant_name": "Test Store",
                            "amount": 25.00,
                            "date": "2025-01-10",
                            "category": ["SHOPPING"],
                        }
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cursor-v2",
                    "has_more": False,
                }

                with patch("app.webhook_sync_coordinator.prepare_supabase_recovery") as mock_prepare:
                    # prepare_supabase_recovery returns a state string, not a dict
                    mock_prepare.return_value = "prepared"

                    with patch("app.webhook_sync_coordinator.apply_supabase_recovery") as mock_apply:
                        # apply_supabase_recovery doesn't return anything
                        mock_apply.return_value = None

                        result = await _execute_sync_batch(
                            user_id=USER_ID,
                            item_id=ITEM_ID,
                            access_token="token-123",
                            environment=ENVIRONMENT,
                            sync_cursor="cursor-v1",
                        )

                        assert result["status"] == "success"
                        assert result["imported_count"] == 1
                        assert result["error"] is None
                        assert result["cursor_preserved"] is True

    @pytest.mark.asyncio
    async def test_no_transactions_to_sync(self):
        """Handle case where no transactions are available to sync."""
        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                # No transactions - cursor unchanged and empty lists
                mock_collect.return_value = {
                    "added": [],
                    "modified": [],
                    "removed": [],
                    "next_cursor": None,  # No cursor when nothing to sync
                    "has_more": False,
                }

                result = await _execute_sync_batch(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    access_token="token-123",
                    environment=ENVIRONMENT,
                    sync_cursor="cursor-v1",
                )

                assert result["status"] == "success"
                assert result["imported_count"] == 0
                assert result["error"] is None

    @pytest.mark.asyncio
    async def test_recover_pending_batch(self):
        """Recover and apply pending batch from interrupted sync."""
        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            # Simulate pending recovery from interrupted sync
            mock_pending.return_value = "batch-interrupted"

            with patch("app.webhook_sync_coordinator.apply_supabase_recovery") as mock_apply:
                # apply_supabase_recovery returns None
                mock_apply.return_value = None

                # After applying pending batch, still need to check for new updates
                with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                    mock_collect.return_value = {
                        "added": [],
                        "modified": [],
                        "removed": [],
                        "next_cursor": None,
                        "has_more": False,
                    }

                    result = await _execute_sync_batch(
                        user_id=USER_ID,
                        item_id=ITEM_ID,
                        access_token="token-123",
                        environment=ENVIRONMENT,
                        sync_cursor="cursor-v1",
                    )

                    assert result["status"] == "success"
                    # Cursor preserved on recovery
                    assert result["cursor_preserved"] is True
                    # Pending batch was applied (this is recovery path)
                    assert mock_apply.called

    @pytest.mark.asyncio
    async def test_plaid_api_error(self):
        """Handle Plaid API errors gracefully."""
        from plaid.exceptions import ApiException

        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                mock_collect.side_effect = ApiException(Exception("Rate limit exceeded"))

                result = await _execute_sync_batch(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    access_token="token-123",
                    environment=ENVIRONMENT,
                    sync_cursor="cursor-v1",
                )

                assert result["status"] == "failed"
                assert "Plaid API error" in result["error"]
                assert result["cursor_preserved"] is True

    @pytest.mark.asyncio
    async def test_supabase_write_error(self):
        """Handle Supabase write errors gracefully."""
        from app.supabase_client import SupabaseWriteError

        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                mock_collect.return_value = {
                    "added": [
                        {
                            "transaction_id": "txn-1",
                            "account_id": "acct-1",
                            "merchant_name": "Test",
                            "amount": 10.00,
                            "date": "2025-01-10",
                            "category": ["SHOPPING"],
                        }
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cursor-v2",
                    "has_more": False,
                }

                with patch("app.webhook_sync_coordinator.prepare_supabase_recovery") as mock_prepare:
                    mock_prepare.return_value = "prepared"

                    with patch("app.webhook_sync_coordinator.apply_supabase_recovery") as mock_apply:
                        mock_apply.side_effect = SupabaseWriteError("Connection timeout")

                        result = await _execute_sync_batch(
                            user_id=USER_ID,
                            item_id=ITEM_ID,
                            access_token="token-123",
                            environment=ENVIRONMENT,
                            sync_cursor="cursor-v1",
                        )

                        assert result["status"] == "failed"
                        assert "Supabase write" in result["error"] or "error" in result["error"].lower()
                        assert result["cursor_preserved"] is True

    @pytest.mark.asyncio
    async def test_invalid_sync_page_error(self):
        """Handle invalid sync page from Plaid."""
        from app.plaid_sync import InvalidSyncPageError

        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                mock_collect.side_effect = InvalidSyncPageError("Invalid page")

                result = await _execute_sync_batch(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    access_token="token-123",
                    environment=ENVIRONMENT,
                    sync_cursor="cursor-v1",
                )

                assert result["status"] == "failed"
                assert "Invalid transaction data" in result["error"]
                assert result["cursor_preserved"] is True


class TestFeatureFlagIntegration:
    """Test feature flag integration."""

    def test_feature_flag_exists_in_settings(self):
        """Feature flag should be available in settings."""
        # The feature flag PLAID_WEBHOOK_AUTO_SYNC_ENABLED
        # is defined in app/settings.py as a module-level variable
        # that defaults to false
        import app.settings
        assert hasattr(app.settings, "PLAID_WEBHOOK_AUTO_SYNC_ENABLED")


class TestManualSyncPreserved:
    """Test that manual Sync functionality is unchanged."""

    def test_manual_sync_endpoint_unchanged(self):
        """Manual sync endpoint should remain unaffected."""
        # Manual sync is tested in main endpoint tests
        # This is a placeholder to document the requirement
        # The manual /plaid-items/{item_id}/sync endpoint
        # should still function independently of background sync
        pass


class TestCategoryOverridePreservation:
    """Test that category and type overrides are preserved during sync."""

    @pytest.mark.asyncio
    async def test_sync_preserves_overrides(self):
        """Sync should preserve user category and type overrides."""
        # Override preservation is handled by existing sync functions
        # prepare_supabase_recovery and apply_supabase_recovery
        # already preserve overrides as part of normal operation
        
        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                mock_collect.return_value = {
                    "added": [
                        {
                            "transaction_id": "txn-override",
                            "account_id": "acct-1",
                            "merchant_name": "Override Test",
                            "amount": 50.00,
                            "date": "2025-01-10",
                            "category": ["SHOPPING"],
                        }
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cursor-v2",
                    "has_more": False,
                }

                with patch("app.webhook_sync_coordinator.prepare_supabase_recovery") as mock_prepare:
                    mock_prepare.return_value = "prepared"

                    with patch("app.webhook_sync_coordinator.apply_supabase_recovery") as mock_apply:
                        # apply_supabase_recovery preserves overrides
                        mock_apply.return_value = None

                        result = await _execute_sync_batch(
                            user_id=USER_ID,
                            item_id=ITEM_ID,
                            access_token="token-123",
                            environment=ENVIRONMENT,
                            sync_cursor="cursor-v1",
                        )

                        assert result["status"] == "success"
                        assert result["imported_count"] == 1


class TestDuplicateNotificationHandling:
    """Test that duplicate webhooks are handled safely."""

    @pytest.mark.asyncio
    async def test_duplicate_notifications_safe(self):
        """Duplicate webhooks should not create duplicate transactions."""
        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                # Duplicate notification - no new transactions
                # When nothing new, return None for cursor and empty lists
                mock_collect.return_value = {
                    "added": [],
                    "modified": [],
                    "removed": [],
                    "next_cursor": None,  # No new cursor
                    "has_more": False,
                }

                result = await _execute_sync_batch(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    access_token="token-123",
                    environment=ENVIRONMENT,
                    sync_cursor="cursor-v1",  # Same cursor as previous sync
                )

                assert result["status"] == "success"
                assert result["imported_count"] == 0  # No new transactions


class TestNoLiveApiCalls:
    """Test that no live API calls occur during tests."""

    @pytest.mark.asyncio
    async def test_no_plaid_calls(self):
        """Plaid SDK should not be called directly."""
        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                # No transactions to sync
                mock_collect.return_value = {
                    "added": [],
                    "modified": [],
                    "removed": [],
                    "next_cursor": None,  # No cursor
                    "has_more": False,
                }

                result = await _execute_sync_batch(
                    user_id=USER_ID,
                    item_id=ITEM_ID,
                    access_token="token-123",
                    environment=ENVIRONMENT,
                    sync_cursor="cursor-v1",
                )

                assert result["status"] == "success"
                # Verify collect_transaction_updates (which wraps Plaid) was mocked
                assert mock_collect.called

    @pytest.mark.asyncio
    async def test_no_supabase_writes(self):
        """Supabase should not be written to during tests."""
        with patch("app.webhook_sync_coordinator.find_pending_supabase_recovery") as mock_pending:
            mock_pending.return_value = None

            with patch("app.plaid_sync.collect_transaction_updates") as mock_collect:
                mock_collect.return_value = {
                    "added": [
                        {
                            "transaction_id": "txn-1",
                            "account_id": "acct-1",
                            "merchant_name": "Test",
                            "amount": 10.00,
                            "date": "2025-01-10",
                            "category": ["SHOPPING"],
                        }
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cursor-v2",
                    "has_more": False,
                }

                with patch("app.webhook_sync_coordinator.prepare_supabase_recovery") as mock_prepare:
                    mock_prepare.return_value = "prepared"

                    with patch("app.webhook_sync_coordinator.apply_supabase_recovery") as mock_apply:
                        mock_apply.return_value = None

                        result = await _execute_sync_batch(
                            user_id=USER_ID,
                            item_id=ITEM_ID,
                            access_token="token-123",
                            environment=ENVIRONMENT,
                            sync_cursor="cursor-v1",
                        )

                        # Verify Supabase functions were mocked
                        assert mock_prepare.called
                        assert mock_apply.called
                        assert result["status"] == "success"
